from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.host_sdk import (
    AllocateShellSession,
    CompleteBackgroundShell,
    HostSDKRequest,
    RenewShellSession,
)
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_local
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.host.tests.short_tmp import short_tmp as short_tmp
from base.paths import repo_root, run_dir
from base.sessions.backend import PtySessionBackend
from base.sessions.pty.client import PtyClientConfig
from base.sessions.pty.paths import service_socket_path
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_activity import (
    UserActivity,
    WorkerIdentity,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_wire import (
    LiveOperations,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import (
    HostSDKServer,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.sdk_tools import ProcessSDKRegistration


def _wire(request: HostSDKRequest) -> bytes:
    return ("wire:" + request.model_dump_json()).encode()


def _reply_object(raw: str) -> dict[str, object]:
    parsed = object_of(json.loads, raw)
    assert is_object_dict(parsed)
    return dict(parsed)


async def _request(process: asyncio.subprocess.Process, action: bytes) -> str:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(action + b"\n")
    await process.stdin.drain()
    return (await asyncio.wait_for(process.stdout.readline(), 8)).decode().strip()


@asynccontextmanager
async def _wire_caller(path: Path) -> AsyncGenerator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(__file__).with_name("sdk_tool_child.py")),
        str(path),
        str(OTHER_AGENT),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env={"PATH": os.defpath, "MEIVA_HOME": str(path.parent)},
    )
    try:
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        with suppress(ProcessLookupError):
            _ = await asyncio.wait_for(process.wait(), 5)


async def _settled_agent(
    writes: HostLocalWrites,
    sdk: HostSDKServer,
    pid: int,
    home: Path,
    now: Callable[[], datetime],
) -> ProcessSDKRegistration:
    config = HostHarnessConfig(
        Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
    )
    registration = ProcessSDKRegistration()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        registration.follow(sdk.tools(turn, config), pid)
        return HostTurnResult(
            harness="claude_code",
            session_id="fixture-session",
            provider_turn_id="fixture-turn",
            evidence_ref="sealed:fixture",
        )

    executor = HostTurnExecutor(writes, execute, now)
    record = await executor.run_next(AGENT)
    assert record is not None and record.status is HostTurnStatus.COMPLETED
    return registration


class _Clock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


class _WakeRecorder:
    def __init__(self) -> None:
        self.woken: list[UUID] = []

    def wake(self, agent: UUID) -> None:
        self.woken.append(agent)


def _host(home: Path, waker: _WakeRecorder) -> HostLocalWrites:
    (home / str(AGENT)).mkdir(parents=True, exist_ok=True)
    run_dir(home).mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 5.0, Lock()
    )
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, waker)
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    _ = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey("node-send-v2:0190a000-0000-4a2f-8180-4641140eeb2e"),
            "chat",
            "initial turn",
        )
    )
    return writes


@asynccontextmanager
async def _running_turn(writes: HostLocalWrites, clock: _Clock) -> AsyncGenerator[HostTurnInput]:
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()
    release = asyncio.Event()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(turn)
        _ = await release.wait()
        return HostTurnResult(
            harness="meiva",
            session_id="sess-1",
            provider_turn_id="turn-1",
            evidence_ref="ev-1",
        )

    turns = HostTurnExecutor(writes, execute, clock.now)
    runner = asyncio.create_task(turns.run_next(AGENT))
    try:
        yield await asyncio.wait_for(entered.get(), timeout=5.0)
    finally:
        release.set()
        _ = await asyncio.wait_for(runner, timeout=5.0)


@asynccontextmanager
async def _pty_service(home: Path) -> AsyncGenerator[PtySessionBackend]:
    run = run_dir(home)
    run.mkdir(parents=True, exist_ok=True)
    sock = service_socket_path(run)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(home)),
        "PYTHONPATH": f"{repo_root()}:{os.environ.get('PYTHONPATH', '')}",
        "MEIVA_NODE_HOME": str(home),
        "MEIVA_HOME": str(home / "meiva"),
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "services.agent_runner.pty_sessions.daemon",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        for _ in range(150):
            if sock.exists():
                break
            await asyncio.sleep(0.05)
        assert sock.exists(), f"pty-sessions socket did not bind at {sock}"
        yield PtySessionBackend(PtyClientConfig(socket_path=sock), home)
    finally:
        proc.terminate()
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(proc.wait(), timeout=5.0)
        if proc.returncode is None:
            proc.kill()
            _ = await asyncio.wait_for(proc.wait(), timeout=2.0)


async def _run_codeact_in_turn(
    sdk: HostSDKServer,
    turn: HostTurnInput,
    workspace: Path,
    action: str,
    *,
    disabled: tuple[str, ...] = ("agents", "ui"),
) -> dict[str, object]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(workspace)),
        "PYTHONPATH": f"{repo_root()}:{os.environ.get('PYTHONPATH', '')}",
        "MEIVA_NODE_HOME": str(workspace.parent / "host"),
        "MEIVA_HOME": str(workspace.parent / "meiva"),
        HOST_SDK_SOCKET_ENV: str(sdk.path),
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).with_name("test_host_shells.py")),
        action,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    assert proc.pid is not None
    with sdk.register_harness_process(
        turn.inbound.receipt.agent, workspace, proc.pid, disabled=disabled
    ):
        out, err = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    assert proc.returncode == 0, f"codeact failed ({proc.returncode}): {err.decode()}"
    return json.loads(out.decode())


def _read_system_inbox(writes: HostLocalWrites) -> list[tuple[str, str, str]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _state):
        rows = conn.execute(
            "SELECT principal, kind, content FROM host_inbox WHERE principal = 'system' ORDER BY id"
        ).fetchall()
    return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


def _make_shells(writes: HostLocalWrites, home: Path, clock: _Clock) -> HostShells:
    counter = count(1)
    return HostShells(writes, home, clock.now, token_factory=lambda: f"tok-{next(counter)}")


def _wire_shell_capabilities(
    sdk: HostSDKServer,
    writes: HostLocalWrites,
    home: Path,
    clock: _Clock,
    shells: HostShells,
) -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.tests.birth_fixture import (
        capability_bridge,
    )

    async def no_turn(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("shell capability tests run no turn")

    sdk.register_external_bridge(
        capability_bridge(
            state_dir=home / "state",
            local_node="mini",
            writes=writes,
            provider_roster={AGENT: Harness.MEIVA},
            aliases=None,
            turns=HostTurnExecutor(writes, no_turn, clock.now),
            clock=clock.now,
            allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000901"),
            lifecycle=LifecycleAccess(shells=shells),
        )
    )


async def _assert_activity_shell_count(activity: UserActivity, expected: int) -> None:
    row = await activity.read(
        AGENT,
        LiveOperations(submit=True, stop=True),
        lambda _state: None,
        include_schedules=False,
        include_workers=True,
    )
    assert row is not None
    assert row.active_shells_count == expected
    assert row.worker is not None and row.worker.active_shells_count == expected


@pytest.mark.asyncio
async def test_codeact_shells_lifecycle_and_active_counts(short_tmp: Path) -> None:
    home = short_tmp.resolve()
    workspace = (home / "workspace").resolve()
    workspace.mkdir()
    clock = _Clock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    waker = _WakeRecorder()
    writes = _host(home, waker)
    shells = _make_shells(writes, home, clock)

    activity = UserActivity(
        writes,
        {AGENT: Harness.MEIVA},
        None,
        lambda _agent: (),
        {},
        {
            AGENT: WorkerIdentity(
                parent=OTHER_AGENT,
                alias=405,
                label="worker",
                display_to_user=False,
                model="claude",
            )
        },
        shells.active_count,
        running_inbox=lambda _agent: None,
    )

    async with (
        _running_turn(writes, clock) as turn,
        _pty_service(home) as backend,
        AsyncExitStack() as stack,
    ):
        sdk = HostSDKServer(
            host_sdk_socket_path(home, stack),
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
        )
        _wire_shell_capabilities(sdk, writes, home, clock, shells)
        _ = await stack.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))

        assert shells.active_count(AGENT) == 0
        await _assert_activity_shell_count(activity, 0)

        res = await _run_codeact_in_turn(sdk, turn, workspace, "lifecycle-create")
        assert res["rc"] == 0
        assert Path(str(res["pwd"])).resolve() == workspace
        assert res["sid"] == 0
        assert "HELLO_HOST_SHELL" in str(res["cap"])
        assert res["listed"] == {"0": "dev-box"}
        assert shells.active_count(AGENT) == 1
        assert (shells.db_path.stat().st_mode & 0o777) == 0o600
        await _assert_activity_shell_count(activity, 1)

        killed = await _run_codeact_in_turn(sdk, turn, workspace, "lifecycle-kill")
        assert killed["listed"] == {}
        assert shells.active_count(AGENT) == 0
        assert backend.list_sessions() == []
        await _assert_activity_shell_count(activity, 0)


@pytest.mark.asyncio
async def test_ttl_reaper_kills_expired_pty_session(short_tmp: Path) -> None:
    home = short_tmp.resolve()
    workspace = (home / "workspace").resolve()
    workspace.mkdir()
    clock = _Clock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    waker = _WakeRecorder()
    writes = _host(home, waker)
    shells = _make_shells(writes, home, clock)

    async with (
        _running_turn(writes, clock) as turn,
        _pty_service(home) as backend,
        AsyncExitStack() as stack,
    ):
        sdk = HostSDKServer(
            host_sdk_socket_path(home, stack),
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
        )
        _wire_shell_capabilities(sdk, writes, home, clock, shells)
        _ = await stack.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))

        res = await _run_codeact_in_turn(sdk, turn, workspace, "ttl-create")
        assert res["sid"] == 0
        assert shells.active_count(AGENT) == 1
        assert len(backend.list_sessions()) == 1

        clock.advance(15)
        reaped = await asyncio.to_thread(shells.sweep_once)
        assert reaped == 1
        assert shells.active_count(AGENT) == 0
        assert backend.list_sessions() == []


@pytest.mark.asyncio
async def test_run_background_delivers_completion_inbox_and_wakes(short_tmp: Path) -> None:
    home = short_tmp.resolve()
    workspace = (home / "workspace").resolve()
    workspace.mkdir()
    clock = _Clock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    waker = _WakeRecorder()
    writes = _host(home, waker)
    shells = _make_shells(writes, home, clock)

    async with _running_turn(writes, clock) as turn, _pty_service(home), AsyncExitStack() as stack:
        sdk = HostSDKServer(
            host_sdk_socket_path(home, stack),
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
        )
        _wire_shell_capabilities(sdk, writes, home, clock, shells)
        _ = await stack.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))

        waker.woken.clear()
        res = await _run_codeact_in_turn(sdk, turn, workspace, "bg-start")
        assert res["sid"] == 0
        log_path = Path(str(res["log"]))
        assert log_path.parent == workspace / ".shell_logs"

        for _ in range(60):
            if _read_system_inbox(writes):
                break
            await asyncio.sleep(0.1)
        messages = _read_system_inbox(writes)
        assert len(messages) == 1
        principal, kind, content = messages[0]
        assert principal == "system"
        assert kind == "chat"
        assert "build-job" in content
        assert "exit code 0" in content
        assert "LINE_TWO" in content
        assert str(log_path) in content
        assert AGENT in waker.woken


def test_background_notify_policies_and_sweep_fallback(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    workspace = (home / "workspace").resolve()
    workspace.mkdir()
    clock = _Clock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    waker = _WakeRecorder()
    writes = _host(home, waker)
    shells = _make_shells(writes, home, clock)

    ok_job = shells.allocate(
        AGENT,
        AllocateShellSession(
            label="ok-job",
            cwd=str(workspace),
            ttl_seconds=60,
            is_background=True,
            notify_policy="on_failure",
        ),
        workspace=workspace,
    )
    assert ok_job.log_path is not None
    Path(ok_job.log_path).parent.mkdir(parents=True, exist_ok=True)
    Path(ok_job.log_path).write_text("all good\n[exit 0]\n")
    assert shells.sweep_once() == 1
    assert _read_system_inbox(writes) == []

    silent_job = shells.allocate(
        AGENT,
        AllocateShellSession(
            label="silent-job",
            cwd=str(workspace),
            ttl_seconds=60,
            is_background=True,
            notify_policy="never",
        ),
        workspace=workspace,
    )
    assert silent_job.log_path is not None
    Path(silent_job.log_path).write_text("boom\n[exit 1]\n")
    assert shells.sweep_once() == 1
    assert _read_system_inbox(writes) == []

    waker.woken.clear()
    fail_job = shells.allocate(
        AGENT,
        AllocateShellSession(
            label="fail-job",
            cwd=str(workspace),
            ttl_seconds=60,
            is_background=True,
            notify_policy="on_failure",
        ),
        workspace=workspace,
    )
    assert fail_job.log_path is not None
    Path(fail_job.log_path).write_text("err line 1\nerr line 2\n[exit 2]\n")
    assert shells.sweep_once() == 1
    messages = _read_system_inbox(writes)
    assert len(messages) == 1
    assert "fail-job" in messages[0][2]
    assert "exit code 2" in messages[0][2]
    assert "err line 2" in messages[0][2]
    assert AGENT in waker.woken


async def test_socket_shell_errors_and_detached_completion_tokens_use_the_real_store(
    tmp_path: Path,
) -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.tests.birth_fixture import (
        capability_bridge,
    )

    home = tmp_path.resolve()
    writes = _host(home, _WakeRecorder())
    now = [datetime(2026, 12, 17, tzinfo=UTC)]
    proof = "tok-1"
    other_proof = "wrong"
    tokens = iter([proof])
    shells = HostShells(writes, home, lambda: now[0], token_factory=lambda: next(tokens))

    async def no_turn(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("shell capability tests run no turn")

    executor = HostTurnExecutor(writes, no_turn, lambda: now[0])
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: Harness.CLAUDE_CODE},
                aliases=None,
                turns=executor,
                clock=lambda: now[0],
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000994"),
                lifecycle=LifecycleAccess(shells=shells),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_wire_caller(path))
        outsider = await lifetime.enter_async_context(_wire_caller(path))
        _ = await _settled_agent(writes, sdk, caller.pid, home, lambda: now[0])
        assert _reply_object(
            await _request(caller, _wire(RenewShellSession(session_id=42, ttl_seconds=60)))
        ) == {"result": "refused", "reason": "shell_not_found"}

        allocated = _reply_object(
            await _request(
                caller,
                _wire(
                    AllocateShellSession(
                        cwd=str(home),
                        ttl_seconds=60,
                        label="expiring",
                    )
                ),
            )
        )
        assert allocated["result"] == "shell_allocated"
        session_id = allocated["session_id"]
        assert isinstance(session_id, int)
        now[0] += timedelta(seconds=61)
        assert _reply_object(
            await _request(caller, _wire(RenewShellSession(session_id=session_id, ttl_seconds=60)))
        ) == {"result": "refused", "reason": "shell_expired"}

        background = _reply_object(
            await _request(
                caller,
                _wire(
                    AllocateShellSession(
                        cwd=str(home),
                        ttl_seconds=60,
                        label="bg",
                        is_background=True,
                        notify_policy="never",
                    )
                ),
            )
        )
        assert background["result"] == "shell_allocated"
        assert background["completion_token"] == proof
        background_id = background["session_id"]
        assert isinstance(background_id, int)
        missing_token = CompleteBackgroundShell(agent=AGENT, session_id=background_id, exit_code=0)
        assert _reply_object(await _request(outsider, _wire(missing_token))) == {
            "result": "refused",
            "reason": "unauthorized",
        }
        missing_agent = CompleteBackgroundShell(
            session_id=background_id, exit_code=0, completion_token=proof
        )
        assert _reply_object(await _request(outsider, _wire(missing_agent))) == {
            "result": "refused",
            "reason": "unauthorized",
        }
        wrong_token = CompleteBackgroundShell(
            agent=AGENT, session_id=background_id, exit_code=0, completion_token=other_proof
        )
        assert _reply_object(await _request(outsider, _wire(wrong_token))) == {
            "result": "refused",
            "reason": "unauthorized",
        }
        assert [row.session_id for row in shells.active_rows(AGENT)] == [background_id]
        valid = CompleteBackgroundShell(
            agent=AGENT, session_id=background_id, exit_code=0, completion_token=proof
        )
        assert _reply_object(await _request(outsider, _wire(valid))) == {
            "result": "shell_background_completed",
            "delivered": False,
        }
        assert shells.active_rows(AGENT) == ()


def _emit(payload: dict[str, object]) -> None:
    _ = sys.stdout.write(json.dumps(payload) + "\n")


def _run_child_cli(action: str) -> None:
    import time

    import meiva

    if action == "lifecycle-create":
        out, _err, rc = meiva.shell.run("pwd")
        sid = meiva.shell.sessions.new("dev-box", ttl=120)
        meiva.shell.sessions.send(sid, "echo HELLO_HOST_SHELL")
        time.sleep(0.3)
        cap = meiva.shell.sessions.capture(sid, lines=50)
        listed = meiva.shell.sessions.list()
        renewed = meiva.shell.sessions.renew(sid, ttl=300)
        _emit(
            {
                "pwd": out.strip(),
                "rc": rc,
                "sid": sid,
                "cap": cap,
                "listed": listed,
                "renewed": renewed.isoformat(),
            }
        )
        return
    if action == "lifecycle-kill":
        meiva.shell.sessions.send_keys(0, "C-c")
        meiva.shell.sessions.kill(0)
        _emit({"listed": meiva.shell.sessions.list()})
        return
    if action == "ttl-create":
        _emit({"sid": meiva.shell.sessions.new("ephemeral", ttl=10)})
        return
    if action == "bg-start":
        sid, log = meiva.shell.run_background(
            "sleep 0.2; echo LINE_ONE; echo LINE_TWO",
            name="build-job",
            timeout=60,
            notify="always",
        )
        _emit({"sid": sid, "log": log})
        return
    raise ValueError(f"unknown child action {action!r}")


if __name__ == "__main__":
    _run_child_cli(sys.argv[1])
