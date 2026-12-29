from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from sqlite3 import DatabaseError
from threading import Lock
from uuid import UUID

import psutil
import pytest
from pydantic import TypeAdapter

from base.api_contracts.conversation.chat.live_chat import LiveOperations
from base.api_contracts.host.capabilities.host_capability_wire.messages import HostSDKRequest
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    AllocateShellSession,
    CompleteBackgroundShell,
    RenewShellSession,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Deadline
from base.daemon.pty.backend import PtySessionBackend
from base.daemon.pty.client import PtyClientConfig
from base.daemon.pty.paths import service_socket_path
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.paths import agent_workspace_path, repo_root, run_dir
from mmhr.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    NotStarted,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
    background,
)
from mmhr.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from mmhr.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from mmhr.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from mmhr.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
)
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from mmhr.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from mmhr.host.tests.short_tmp import short_tmp as short_tmp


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
    record_hosted(writes.node.host_db, AGENT)
    return writes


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
        "mmhr.pty_sessions.daemon",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        assert await _until(sock.exists), f"pty-sessions socket did not bind at {sock}"
        yield PtySessionBackend(PtyClientConfig(socket_path=sock), home)
    finally:
        proc.terminate()
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(proc.wait(), timeout=5.0)
        if proc.returncode is None:
            proc.kill()
            _ = await asyncio.wait_for(proc.wait(), timeout=2.0)


async def _run_code_mode(
    sdk: HostSDKServer,
    meiva_home: Path,
    action: str,
) -> dict[str, object]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(meiva_home)),
        "PYTHONPATH": f"{repo_root()}:{os.environ.get('PYTHONPATH', '')}",
        "MEIVA_NODE_HOME": str(meiva_home),
        "MEIVA_HOME": str(meiva_home),
        HOST_SDK_SOCKET_ENV: str(sdk.path),
        "MEIVA_AGENT_ID": str(AGENT),
        "MEIVA_EXTERNAL_TOOL": "1",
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
    with sdk.register_harness_process(AGENT, proc.pid):
        out, err = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    assert proc.returncode == 0, f"Code Mode failed ({proc.returncode}): {err.decode()}"
    return TypeAdapter(dict[str, object]).validate_json(out)


def _read_system_inbox(writes: HostLocalWrites) -> list[tuple[str, str, str]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _state):
        rows = conn.execute(
            "SELECT principal, kind, content FROM host_inbox WHERE principal = 'system' ORDER BY id"
        ).fetchall()
    return TypeAdapter(list[tuple[str, str, str]]).validate_python(rows)


def _make_shells(writes: HostLocalWrites, home: Path, clock: _Clock) -> HostShells:
    counter = count(1)
    shells = HostShells(
        writes, home, clock.now, meiva_home=home, token_factory=lambda: f"tok-{next(counter)}"
    )
    shells.open()
    return shells


def _wire_shell_capabilities(
    sdk: HostSDKServer,
    writes: HostLocalWrites,
    home: Path,
    clock: _Clock,
    shells: HostShells,
) -> None:
    from mmhr.deploy_tools.composition.tests.host.birth_fixture import (
        capability_bridge,
    )

    sdk.register_external_bridge(
        capability_bridge(
            state_dir=home / "state",
            local_node="mini",
            writes=writes,
            provider_roster={AGENT: Harness.MEIVA},
            turns=RecordedTurns(),
            clock=clock.now,
            allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000901"),
            lifecycle=LifecycleAccess(shells=shells),
        )
    )


async def _assert_activity_shell_count(activity: UserActivity, expected: int) -> None:
    row = await activity.read(
        AGENT,
        LiveOperations(stop=True),
        include_schedules=False,
        include_workers=True,
    )
    assert row is not None
    assert row.active_shells_count == expected
    assert row.worker is not None and row.worker.active_shells_count == expected


@pytest.mark.asyncio
async def test_code_mode_shells_lifecycle_and_active_counts(short_tmp: Path) -> None:
    home = short_tmp.resolve()
    workspace = agent_workspace_path(home, AGENT)
    workspace.mkdir(parents=True)
    clock = _Clock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    waker = _WakeRecorder()
    writes = _host(home, waker)
    shells = _make_shells(writes, home, clock)

    activity = UserActivity(
        writes,
        {AGENT: Harness.MEIVA},
        lambda _agent: None,
        background(),
        {},
        {
            AGENT: WorkerIdentity(
                parent=OTHER_AGENT,
                label="worker",
                born_displayed=False,
                model="claude",
            )
        },
        shells.active_counts,
        running_turn_id=lambda _agent: None,
    )

    async with (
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

        assert shells.active_counts((AGENT,)) == {}
        await _assert_activity_shell_count(activity, 0)

        res = await _run_code_mode(sdk, home, "lifecycle-create")
        assert res["rc"] == 0
        assert Path(str(res["pwd"])).resolve() == workspace
        assert res["sid"] == 0
        assert "HELLO_HOST_SHELL" in str(res["cap"])
        assert res["listed"] == {"0": "dev-box"}
        assert shells.active_counts((OTHER_AGENT, AGENT)) == {AGENT: 1}
        assert shells.active_counts((OTHER_AGENT,)) == {}
        assert (shells.db_path.stat().st_mode & 0o777) == 0o600
        await _assert_activity_shell_count(activity, 1)

        killed = await _run_code_mode(sdk, home, "lifecycle-kill")
        assert killed["listed"] == {}
        assert shells.active_counts((AGENT,)) == {}
        assert backend.list_sessions() == []
        await _assert_activity_shell_count(activity, 0)


@pytest.mark.asyncio
async def test_ttl_reaper_kills_expired_pty_session(short_tmp: Path) -> None:
    home = short_tmp.resolve()
    workspace = agent_workspace_path(home, AGENT)
    workspace.mkdir(parents=True)
    clock = _Clock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    waker = _WakeRecorder()
    writes = _host(home, waker)
    shells = _make_shells(writes, home, clock)

    async with (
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

        res = await _run_code_mode(sdk, home, "ttl-create")
        assert res["sid"] == 0
        assert shells.active_counts((AGENT,)) == {AGENT: 1}
        assert len(backend.list_sessions()) == 1

        clock.advance(15)
        reaped = await asyncio.to_thread(shells.sweep_once)
        assert reaped == 1
        assert shells.active_counts((AGENT,)) == {}
        assert backend.list_sessions() == []


@pytest.mark.asyncio
async def test_run_background_delivers_completion_inbox_and_wakes(short_tmp: Path) -> None:
    home = short_tmp.resolve()
    workspace = agent_workspace_path(home, AGENT)
    workspace.mkdir(parents=True)
    clock = _Clock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    waker = _WakeRecorder()
    writes = _host(home, waker)
    shells = _make_shells(writes, home, clock)

    async with _pty_service(home) as backend, AsyncExitStack() as stack:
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
        res = await _run_code_mode(sdk, home, "bg-start")
        assert res["sid"] == 0
        log_path = Path(str(res["log"]))
        assert log_path.parent == workspace / ".shell_logs"

        _ = await _until(lambda: bool(_read_system_inbox(writes)))
        messages = _read_system_inbox(writes)
        assert len(messages) == 1, await asyncio.to_thread(
            _completion_diagnostic, log_path, backend
        )
        principal, kind, content = messages[0]
        assert principal == "system"
        assert kind == "background_task"
        assert "build-job" in content
        assert "exit code 0" in content
        assert "LINE_TWO" in content
        assert str(log_path) in content
        assert AGENT in waker.woken


def _completion_diagnostic(log_path: Path, backend: PtySessionBackend) -> str:
    try:
        log = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log = str(exc)
    output = [f"Background log {log_path}\n{log}"]
    for name in backend.list_sessions():
        try:
            capture = backend.capture_pane(name, lines=50)
        except RuntimeError as exc:
            capture = str(exc)
        output.append(f"PTY {name}\n{capture}")
    return "\n".join(output)


@asynccontextmanager
async def _shell_host(
    home: Path, workspace: Path
) -> AsyncGenerator[tuple[HostSDKServer, HostLocalWrites, HostShells, PtySessionBackend]]:
    workspace.mkdir(parents=True)
    clock = _Clock(datetime.now(UTC))
    writes = _host(home, _WakeRecorder())
    shells = _make_shells(writes, home, clock)
    async with _pty_service(home) as backend, AsyncExitStack() as stack:
        sdk = HostSDKServer(
            host_sdk_socket_path(home, stack), Path(sys.executable), os.getpid(), writes, None
        )
        _wire_shell_capabilities(sdk, writes, home, clock, shells)
        _ = await stack.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        yield sdk, writes, shells, backend


@dataclass(frozen=True)
class _Moved:
    session_id: int
    output_path: str
    pid: int
    stdout: str
    stderr: str
    elapsed_s: float
    message: str


_MOVED = TypeAdapter(_Moved)


# A hang limit for integration tests that spin up real processes on CI.
_SHELL_WAIT_S = 60.0


async def _until(condition: Callable[[], bool]) -> bool:
    deadline = Deadline.after(SYSTEM_TIMERS, _SHELL_WAIT_S)
    while (left := deadline.left()) is not None:
        if condition():
            return True
        await deadline.timers.asleep(min(left, 0.1))
    return condition()


# meiva:note
# The caller is a real process that exits before the command does. The command prints its own pid
# before and after the move, so equal pids in the log mean the process was moved, not restarted.
@pytest.mark.asyncio
async def test_run_moves_a_slow_command_to_the_background_and_reports_its_end(
    short_tmp: Path,
) -> None:
    home = short_tmp.resolve()
    workspace = agent_workspace_path(home, AGENT)
    async with _shell_host(home, workspace) as (sdk, writes, shells, _backend):
        moved = _MOVED.validate_python(await _run_code_mode(sdk, home, "run-moves"))
        pid = moved.pid
        command_pid = moved.stdout.removeprefix("early ").strip()
        assert (moved.session_id, moved.stderr) == (0, "warned\n")
        assert "background shell 0" in moved.message
        assert moved.elapsed_s >= 1.0
        assert psutil.pid_exists(pid)
        rows = shells.active_rows(AGENT)
        assert [(row.session_id, row.is_background) for row in rows] == [(0, True)]
        assert _read_system_inbox(writes) == []

        (workspace / "go").touch()
        assert await _until(lambda: bool(_read_system_inbox(writes)))
        log = Path(moved.output_path).read_text().splitlines()
        assert sorted(log[:2]) == [f"early {command_pid}", "warned"]
        assert log[2:] == [f"late {command_pid}", "[exit 7]"]
        assert ["exit code 7" in text for _, _, text in _read_system_inbox(writes)] == [True]
        assert shells.active_rows(AGENT) == ()
        assert await _until(lambda: not _group_alive(pid))


@pytest.mark.asyncio
async def test_killing_a_moved_command_stops_its_whole_process_group(short_tmp: Path) -> None:
    home = short_tmp.resolve()
    workspace = agent_workspace_path(home, AGENT)
    async with _shell_host(home, workspace) as (sdk, _writes, shells, backend):
        moved = _MOVED.validate_python(await _run_code_mode(sdk, home, "run-moves-tree"))
        pid = moved.pid
        child = int(moved.stdout)
        assert os.getpgid(child) == pid

        assert await _run_code_mode(sdk, home, "kill-first") == {"listed": {}}
        assert await _until(lambda: not _group_alive(pid))
        assert not psutil.pid_exists(child)
        assert shells.active_rows(AGENT) == ()
        assert backend.list_sessions() == []


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        # macOS answers EPERM for a group whose members have all exited but are not reaped yet.
        return False
    return True


def test_background_notify_policies_and_sweep_fallback(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    workspace = agent_workspace_path(home, AGENT)
    workspace.mkdir(parents=True)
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
    from mmhr.deploy_tools.composition.tests.host.birth_fixture import (
        capability_bridge,
    )

    home = tmp_path.resolve()
    writes = _host(home, _WakeRecorder())
    now = [datetime(2026, 12, 17, tzinfo=UTC)]
    proof = "tok-1"
    other_proof = "wrong"
    tokens = iter([proof])
    shells = HostShells(
        writes, home, lambda: now[0], meiva_home=home, token_factory=lambda: next(tokens)
    )
    shells.open()

    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: Harness.CLAUDE_CODE},
                turns=RecordedTurns(),
                clock=lambda: now[0],
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000994"),
                lifecycle=LifecycleAccess(shells=shells),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_wire_caller(path))
        outsider = await lifetime.enter_async_context(_wire_caller(path))
        _ = lifetime.enter_context(sdk.register_harness_process(AGENT, caller.pid))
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


async def test_a_closed_store_refuses_with_its_reason_and_loses_no_completion(
    tmp_path: Path,
) -> None:
    from mmhr.deploy_tools.composition.tests.host.birth_fixture import (
        capability_bridge,
    )

    home = tmp_path.resolve()
    writes = _host(home, _WakeRecorder())
    clock = _Clock(datetime(2026, 12, 17, tzinfo=UTC))
    job = _make_shells(writes, home, clock).allocate(
        AGENT,
        AllocateShellSession(label="job", cwd=str(home), ttl_seconds=60, is_background=True),
    )
    assert job.log_path is not None
    Path(job.log_path).parent.mkdir(parents=True)
    # The Host started again, and the store does not open.
    shells = HostShells(writes, home, clock.now, meiva_home=home)
    renamed = shells.db_path.rename(shells.db_path.with_suffix(".away"))
    _ = shells.db_path.write_bytes(b"this is not a database" * 100)
    with pytest.raises(DatabaseError):
        shells.open()

    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: Harness.CLAUDE_CODE},
                turns=RecordedTurns(),
                clock=clock.now,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000994"),
                lifecycle=LifecycleAccess(shells=shells),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_wire_caller(path))
        _ = lifetime.enter_context(sdk.register_harness_process(AGENT, caller.pid))
        for request in (
            AllocateShellSession(cwd=str(home), ttl_seconds=60),
            RenewShellSession(session_id=0, ttl_seconds=60),
            CompleteBackgroundShell(session_id=0, exit_code=0),
        ):
            refused = _reply_object(await _request(caller, _wire(request)))
            assert (refused["result"], refused["reason"]) == ("refused", "unavailable")
            assert "file is not a database" in str(refused["detail"])

    # The command ended meanwhile, and its own report was refused.
    _ = Path(job.log_path).write_text("done\n[exit 0]\n")
    shells.db_path.unlink()
    _ = renamed.rename(shells.db_path)
    shells.open()
    assert (shells.sweep_once(), shells.sweep_once()) == (1, 0)
    ((_, _, notice),) = _read_system_inbox(writes)
    assert "'job' finished with exit code 0" in notice


def test_an_agent_that_takes_no_notice_now_holds_up_no_other_agent(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home, _WakeRecorder())
    (home / str(OTHER_AGENT)).mkdir()
    writes.activate(OTHER_AGENT)
    record_hosted(writes.node.host_db, OTHER_AGENT)
    clock = _Clock(datetime(2026, 12, 17, tzinfo=UTC))
    shells = _make_shells(writes, home, clock)
    first, second = sorted((AGENT, OTHER_AGENT))
    assert first == AGENT
    for agent in (first, second):
        log = home / f"{agent}.log"
        _ = log.write_text("[exit 0]\n")
        _ = shells.allocate(
            agent,
            AllocateShellSession(
                cwd=str(home), ttl_seconds=60, is_background=True, log_path=str(log)
            ),
        )
    writes.unstarted[AGENT] = NotStarted("its database did not open", readable=False)

    assert shells.sweep_once() == 1

    del writes.unstarted[AGENT]
    assert shells.sweep_once() == 1
    assert len(_read_system_inbox(writes)) == 1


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
    if action in ("run-moves", "run-moves-tree"):
        cmd = (
            "echo early $$; echo warned >&2; until [ -e go ]; do sleep 0.1; done; "
            "echo late $$; exit 7"
            if action == "run-moves"
            else "sleep 300 & echo $!; wait"
        )
        try:
            _ = meiva.shell.run(cmd, wait=1)
        except meiva.shell.MovedToBackground as moved:
            _emit({**vars(moved), "message": str(moved)})
        return
    if action == "kill-first":
        meiva.shell.sessions.kill(0)
        _emit({"listed": meiva.shell.sessions.list()})
        return
    raise ValueError(f"unknown child action {action!r}")


if __name__ == "__main__":
    _run_child_cli(sys.argv[1])
