import asyncio
import json
import os
import sqlite3
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Protocol, cast
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.agents.history.live_timeline import LiveTimelinePage
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.host_sdk import (
    AllocateShellSession,
    AskUser,
    CallerIdentity,
    CloseUserQuestion,
    CompleteBackgroundShell,
    HostSDKRefusal,
    HostSDKRequest,
    IdentifyCaller,
    ListShellSessions,
    QuestionClosed,
    QuestionsAsked,
    ReadSelfTimeline,
    ReleaseShellSession,
    RenewShellSession,
    RestartSelf,
    SelfRestartOverlay,
    SetSteps,
    StepsUpdatedResult,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.ask import parse_ask_items
from base.api_contracts.live_chat import AttachedRunStatus
from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance, SubscriptionWindow
from base.api_contracts.user_delivery import parse_set_steps
from base.cluster.authority.peer_contract.legacy_aliases import (
    LegacyAliasEntry,
    index_legacy_aliases,
)
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness import HarnessQuotaExhaustedError
from base.lm.system_note import unwrap_system_note
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities import sdk_routes
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.callers import (
    AgentCaller,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    PendingHarnessRestart,
    QuotaFallbackEntry,
    QuotaTransition,
    StoredRuntimePin,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    compose_handoff,
    prepare_handoff,
    record_handoff,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_calls import (
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import (
    HostSDKServer,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.quota import (
    AccountQuotas,
    QuotaFallback,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnNotSubmittedError,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.sdk_tools import ProcessSDKRegistration

from .birth_fixture import capability_bridge

_NOW = datetime(2026, 12, 17, tzinfo=UTC)
_IDS = TypeAdapter(list[int])


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


async def _no_turn(_turn: HostTurnInput) -> HostTurnResult:
    raise AssertionError("fixture service runs no turn")


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _host(home: Path, *, timeout_s: float = 0) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    (home / "run").mkdir()
    node = HostLocalNode(
        home,
        home / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        timeout_s,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    _ = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey("node-send-v2:00000000-0000-4000-9000-00000000f01a"),
            "chat",
            "request",
        )
    )
    return writes


@asynccontextmanager
async def _caller(path: Path, *, nested: bool) -> AsyncGenerator[asyncio.subprocess.Process]:
    """An SDK caller; nested, it runs as the child of the returned process."""
    env = {"PATH": os.defpath, "MEIVA_HOME": str(path.parent)}
    child = str(Path(__file__).with_name("sdk_tool_child.py"))
    pipe = asyncio.subprocess.PIPE
    if nested:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            child,
            "--as-child",
            str(path),
            str(OTHER_AGENT),
            stdin=pipe,
            stdout=pipe,
            env=env,
        )
    else:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            child,
            str(path),
            str(OTHER_AGENT),
            stdin=pipe,
            stdout=pipe,
            env=env,
        )
    try:
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        with suppress(ProcessLookupError):
            _ = await asyncio.wait_for(process.wait(), 5)


async def _request(process: asyncio.subprocess.Process, action: bytes) -> str:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(action + b"\n")
    await process.stdin.drain()
    return (await asyncio.wait_for(process.stdout.readline(), 8)).decode().strip()


def _wire(request: HostSDKRequest) -> bytes:
    return ("wire:" + request.model_dump_json()).encode()


def _reply_object(raw: str) -> dict[str, object]:
    parsed = object_of(json.loads, raw)
    assert is_object_dict(parsed)
    return dict(parsed)


class _Slots:
    def __init__(self, running: dict[int, tuple[int, datetime]]) -> None:
        self.running = running

    def running_slot(self, pid: int) -> tuple[int, datetime] | None:
        return self.running.get(pid)


class _Gate(Protocol):
    def acquire(self, blocking: bool = True) -> bool: ...

    def release(self) -> None: ...


async def _wait_for_write_transaction(gate: _Gate) -> None:
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        if gate.acquire(blocking=False):
            gate.release()
        else:
            await asyncio.sleep(0.05)
            if not gate.acquire(blocking=False):
                return
            gate.release()
        await asyncio.sleep(0.01)
    raise AssertionError("request did not reach its write transaction")


async def _wait_for_gate_release(gate: _Gate) -> None:
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        if gate.acquire(blocking=False):
            gate.release()
            return
        await asyncio.sleep(0.01)
    raise AssertionError("write transaction did not finish")


def _config(home: Path) -> HostHarnessConfig:
    return HostHarnessConfig(
        Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
    )


async def _settled_turn(
    writes: HostLocalWrites,
    sdk: HostSDKServer,
    pid: int,
    config: HostHarnessConfig,
    turns: list[HostTurnInput] | None = None,
) -> ProcessSDKRegistration:
    """Run one host turn whose provider registers `pid` and leaves it open when the turn settles."""
    registration = ProcessSDKRegistration()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turns is not None:
            turns.append(turn)
        registration.follow(sdk.tools(turn, config), pid)
        return HostTurnResult(
            harness="claude_code",
            session_id="fixture-session",
            provider_turn_id="fixture-turn",
            evidence_ref="sealed:fixture",
            reply_ref="reply:fixture",
        )

    async def resolve(_agent: UUID, _result: HostTurnResult) -> str:
        return "settled"

    executor = HostTurnExecutor(writes, execute, lambda: _NOW, resolve_reply=resolve)
    record = await executor.run_next(AGENT)
    assert record is not None and record.status is HostTurnStatus.COMPLETED
    return registration


async def test_sdk_follows_the_provider_process_after_its_turn_settled(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        delivery = AgentMessageDelivery(writes)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, delivery)
        turns = HostTurnExecutor(writes, _no_turn, lambda: _NOW)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={
                    AGENT: Harness.CLAUDE_CODE,
                    OTHER_AGENT: Harness.CLAUDE_CODE,
                },
                aliases=None,
                turns=turns,
                clock=lambda: _NOW,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000999"),
                agent_calls=AgentPeerCalls(
                    writes,
                    turns,
                    lambda: "fixture-nonce",
                    delivery=delivery,
                    projection=ProjectionReader(writes, now=lambda: _NOW),
                    read_attached_status=_no_attached_status,
                ),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        cli = await lifetime.enter_async_context(_caller(path, nested=True))
        outsider = await lifetime.enter_async_context(_caller(path, nested=False))
        registration = await _settled_turn(writes, sdk, cli.pid, _config(home))

        # A turn the CLI started by itself, or its background sub-agent, calls after the host turn.
        assert await _request(cli, b"identity") == str(AGENT)
        assert await _request(cli, b"set_steps") == "1"
        assert await _request(cli, b"send") == "accepted"
        assert (await _request(outsider, b"identity")).endswith("unauthorized")

        registration.close()
        assert (await _request(cli, b"identity")).endswith("unauthorized")


async def test_sdk_refuses_the_process_once_its_agent_moved(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        turns = HostTurnExecutor(writes, _no_turn, lambda: _NOW)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: Harness.CLAUDE_CODE},
                aliases=None,
                turns=turns,
                clock=lambda: _NOW,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000999"),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        cli = await lifetime.enter_async_context(_caller(path, nested=True))
        registration = await _settled_turn(writes, sdk, cli.pid, _config(home))
        assert await _request(cli, b"identity") == str(AGENT)

        record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
        assert (await _request(cli, b"identity")).endswith("unavailable")
        assert (await _request(cli, b"set_steps")).endswith("unavailable")
        registration.close()


@pytest.mark.parametrize("origin", list(Harness))
async def test_self_restart_and_timeline_use_the_authenticated_process(
    tmp_path: Path, origin: Harness
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    target = {
        Harness.MEIVA: Harness.CLAUDE_CODE,
        Harness.CLAUDE_CODE: Harness.CODEX,
        Harness.CODEX: Harness.ANTIGRAVITY,
        Harness.ANTIGRAVITY: Harness.MEIVA,
    }[origin]
    queued: dict[UUID, PendingHarnessRestart] = {}
    pins: dict[UUID, StoredRuntimePin] = {}

    async def available(agent: UUID, entry: QuotaFallbackEntry) -> bool:
        return agent == AGENT and entry.harness == target

    async def switch(agent: UUID, entry: QuotaFallbackEntry, transition: QuotaTransition) -> bool:
        assert entry.harness == target and queued[agent].transition == transition
        pins[agent] = StoredRuntimePin(
            harness=target, model=entry.model, quota_transition=transition
        )
        del queued[agent]
        return True

    accounts = AccountQuotas(
        (
            SubscriptionAccount(provider="claude", account="fixture"),
            SubscriptionAccount(provider="codex", account="fixture"),
            SubscriptionAccount(provider="antigravity", account="fixture"),
        ),
        "fixture",
        lambda: _NOW,
        tuple,
    )

    async def queue_restart(
        agent: UUID, restart: PendingHarnessRestart, letter: str, authorize: Callable[[], None]
    ) -> None:
        request = await prepare_handoff(
            ProjectionReader(writes, now=lambda: _NOW), agent, restart.transition, letter
        )
        authorize()
        inbox_id = record_handoff(writes, request)
        transition = restart.transition.model_copy(update={"inbox_id": inbox_id})
        queued[agent] = restart.model_copy(update={"transition": transition})

    fallback = QuotaFallback(
        accounts,
        writes,
        pins.get,
        available,
        switch,
        _Wake().wake,
        timeline=_Wake().wake,
        pending=queued.get,
        queue_restart=queue_restart,
        current=lambda _: origin,
        self_restart=True,
    )

    async def timeline(agent: UUID, request: ReadSelfTimeline) -> LiveTimelinePage:
        assert agent == AGENT and request.before is None
        return LiveTimelinePage(entries=(), next_cursor=None)

    executor = HostTurnExecutor(writes, _unexpected_turn, lambda: _NOW)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        executor = HostTurnExecutor(writes, _no_turn, lambda: _NOW)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: origin},
                aliases=None,
                turns=executor,
                clock=lambda: _NOW,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000992"),
                lifecycle=LifecycleAccess(
                    restart=fallback.request_restart,
                    timeline=timeline,
                ),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        turns: list[HostTurnInput] = []
        profile = (
            _config(home) if origin is Harness.MEIVA else replace(_config(home), harness=origin)
        )
        registration = await _settled_turn(writes, sdk, caller.pid, profile, turns=turns)
        _ = lifetime.callback(registration.close)
        if origin is Harness.MEIVA:
            registration.close()
            _ = lifetime.enter_context(
                sdk.register_harness_process(
                    turns[0].inbound.receipt.agent, home, caller.pid, disabled=()
                )
            )

        tables_before = _tables(writes)
        assert await _request(caller, f"restart:{target.value}".encode()) == "queued"
        assert await _request(caller, b"timeline") == "0"
        assert pins == {}
        assert await fallback.admit(AGENT, origin)
        assert queued == {}

    assert _tables(writes) == tables_before
    await _verify_successor_delivery(writes, pins[AGENT].quota_transition, origin, target)


async def test_socket_lifecycle_and_shell_rows_enforce_grants_and_principal_refusals(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    now = datetime(2026, 12, 17, tzinfo=UTC)
    shells = HostShells(writes, home, lambda: now, token_factory=lambda: "tok-1")
    restarts: list[UUID] = []

    async def restart(agent: UUID, request: RestartSelf, authorize: Callable[[], None]) -> None:
        del request
        authorize()
        restarts.append(agent)

    async def timeline(agent: UUID, request: ReadSelfTimeline) -> LiveTimelinePage:
        del request
        assert agent == AGENT
        return LiveTimelinePage(entries=(), next_cursor=None)

    executor = HostTurnExecutor(writes, _no_turn, lambda: now)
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
                clock=lambda: now,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000991"),
                lifecycle=LifecycleAccess(shells=shells, restart=restart, timeline=timeline),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        schedule = await lifetime.enter_async_context(_caller(path, nested=True))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
        sdk.bind_schedules(_Slots({schedule.pid: (3, nominal)}))
        sdk.register_schedule_process(schedule.pid, 3, nominal)
        restart_request = RestartSelf(
            message="m",
            config_overlay=SelfRestartOverlay(harness=Harness.CODEX, llm_model="m"),
        )
        requests: tuple[HostSDKRequest, ...] = (
            AllocateShellSession(cwd=str(home), ttl_seconds=60),
            RenewShellSession(session_id=0, ttl_seconds=60),
            ReleaseShellSession(session_id=0),
            ListShellSessions(),
            CompleteBackgroundShell(session_id=0, exit_code=0),
            restart_request,
            ReadSelfTimeline(),
        )
        for request in requests:
            assert _reply_object(await _request(schedule, _wire(request))) == {
                "result": "refused",
                "reason": "unauthorized",
            }, type(request).__name__

        config = _config(home)
        turns: list[HostTurnInput] = []
        registration = await _settled_turn(writes, sdk, caller.pid, config, turns=turns)
        registration.close()
        for grant, request in (
            ("self.restart", restart_request),
            ("self.timeline", ReadSelfTimeline()),
        ):
            with sdk.register_harness_process(
                turns[0].inbound.receipt.agent, home, caller.pid, disabled=(grant,)
            ):
                assert _reply_object(await _request(caller, _wire(request))) == {
                    "result": "refused",
                    "reason": "unauthorized",
                }, grant
        with sdk.register_harness_process(
            turns[0].inbound.receipt.agent, home, caller.pid, disabled=()
        ):
            assert _reply_object(await _request(caller, _wire(restart_request))) == {
                "result": "restart_queued"
            }
            timeline_reply = _reply_object(await _request(caller, _wire(ReadSelfTimeline())))
            assert timeline_reply["result"] == "self_timeline_read"
    assert restarts == [AGENT]


async def test_socket_lifecycle_rows_report_missing_hooks(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    now = datetime(2026, 12, 17, tzinfo=UTC)
    executor = HostTurnExecutor(writes, _no_turn, lambda: now)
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
                clock=lambda: now,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000993"),
                lifecycle=LifecycleAccess(),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        _ = await _settled_turn(writes, sdk, caller.pid, _config(home))
        restart = RestartSelf(
            message="m",
            config_overlay=SelfRestartOverlay(harness=Harness.CODEX, llm_model="m"),
        )
        assert _reply_object(await _request(caller, _wire(restart))) == {
            "result": "refused",
            "reason": "unauthorized",
        }
        assert _reply_object(await _request(caller, _wire(ReadSelfTimeline()))) == {
            "result": "refused",
            "reason": "unavailable",
        }


async def test_socket_self_timeline_rechecks_the_live_claim_after_the_read(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    now = datetime(2026, 12, 17, tzinfo=UTC)
    reads: list[UUID] = []

    async def timeline(agent: UUID, request: ReadSelfTimeline) -> LiveTimelinePage:
        del request
        reads.append(agent)
        record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
        return LiveTimelinePage(entries=(), next_cursor=None)

    executor = HostTurnExecutor(writes, _no_turn, lambda: now)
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
                clock=lambda: now,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000995"),
                lifecycle=LifecycleAccess(timeline=timeline),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        _ = await _settled_turn(writes, sdk, caller.pid, _config(home))
        assert _reply_object(await _request(caller, _wire(ReadSelfTimeline()))) == {
            "result": "refused",
            "reason": "unavailable",
        }
    assert reads == [AGENT]


async def test_socket_question_and_steps_writes_recheck_the_live_caller_inside_the_transaction(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, timeout_s=5.0)
    now = _NOW
    executor = HostTurnExecutor(writes, _no_turn, lambda: now)
    questions = HostQuestions(writes, lambda: now)
    steps = HostSteps(writes, lambda: now)
    database = home / str(AGENT) / "agent.db"
    gate = cast(_Gate, writes.node.commit_gate)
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
                clock=lambda: now,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000996"),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        config = _config(home)
        turns: list[HostTurnInput] = []
        _ = await _settled_turn(writes, sdk, caller.pid, config, turns=turns)

        async def fail_claim_after_death(request: HostSDKRequest) -> None:
            dying = await lifetime.enter_async_context(_caller(path, nested=False))
            with sdk.register_harness_process(
                turns[0].inbound.receipt.agent, home, dying.pid, disabled=()
            ):
                lock = sqlite3.connect(database, autocommit=True, timeout=5)
                _ = lock.execute("BEGIN IMMEDIATE")
                try:
                    assert dying.stdin is not None
                    dying.stdin.write(_wire(request) + b"\n")
                    await dying.stdin.drain()
                    await _wait_for_write_transaction(gate)
                    dying.kill()
                    _ = await dying.wait()
                    _ = lock.execute("COMMIT")
                finally:
                    lock.close()
                await _wait_for_gate_release(gate)

        ask_request = AskUser(
            body=parse_ask_items([{"title": "Which option?"}]), operation_key="claim-ask"
        )
        await fail_claim_after_death(ask_request)
        assert questions.read(AGENT) == []

        opened = _reply_object(
            await _request(
                caller,
                _wire(
                    AskUser(
                        body=parse_ask_items([{"title": "Keep open?"}]),
                        operation_key="open-ask",
                    )
                ),
            )
        )
        assert opened["result"] == "questions_asked"
        ids = _IDS.validate_python(opened["ids"])
        assert len(ids) == 1
        question_id = ids[0]
        await fail_claim_after_death(CloseUserQuestion(id=question_id))
        assert [question.id for question in questions.read(AGENT)] == [question_id]

        steps_request = SetSteps(
            goal="Ship the fix",
            steps=parse_set_steps(
                "Ship the fix", [{"title": "Phase 1", "status": "in_progress"}]
            ).steps,
            operation_key="claim-steps",
        )
        await fail_claim_after_death(steps_request)
        assert steps.read(AGENT).steps == []


async def _unexpected_turn(_turn: HostTurnInput) -> HostTurnResult:
    pytest.fail("The snapshot reader cannot run a turn")


async def _verify_successor_delivery(
    writes: HostLocalWrites,
    transition: QuotaTransition | None,
    origin: Harness,
    target: Harness,
) -> None:
    delivered: list[tuple[str, ...]] = []
    tables_before = _tables(writes)

    async def verify_successor(turn: HostTurnInput) -> HostTurnResult:
        if not delivered:
            assert _tables(writes) == tables_before
        notes = compose_handoff(turn)
        assert all(
            note.additional_kwargs.get("meiva_note_tag") == "harness_switch" for note in notes
        )
        delivered.append(tuple(note.text for note in notes))
        if len(delivered) == 1:
            raise HostTurnNotSubmittedError("fixture refused before send")
        letter, handoff = (unwrap_system_note(note.text) for note in notes)
        assert letter.partition("\n\n")[2] == " \nGoal: transfer this turn. \u72b6\u6001\r\n" * 800
        assert f"Previous harness: {origin.value}. Current harness: {target.value}." in handoff
        assert "the Agent requested a switch at turn end" in handoff
        return HostTurnResult(
            harness="claude_code",
            session_id="fixture-successor",
            provider_turn_id="fixture-turn",
            evidence_ref="sealed:successor",
        )

    assert transition is not None and transition.inbox_id is not None
    handoff = (transition.inbox_id, transition.wake is True)
    executor = HostTurnExecutor(
        writes, verify_successor, lambda: _NOW, active_handoff=lambda _: handoff
    )
    failure = await executor.run_next(AGENT)
    assert failure is not None and failure.failure_reason is HostTurnFailure.NOT_SUBMITTED
    assert await executor.run_next(AGENT) is None

    _ = writes.accept(
        InboundRequest(AGENT, OriginPrincipal("system"), OperationKey("next"), "chat", "Next input")
    )
    assert await executor.run_next(AGENT) is not None
    assert delivered[0] == delivered[1]
    assert await executor.run_next(AGENT) is None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT count(*) FROM host_inbox WHERE payload_json LIKE '%Goal: transfer this turn.%'"
        ).fetchone() == (1,)


def _tables(writes: HostLocalWrites) -> tuple[object, ...]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return tuple(
            conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name")
        )


async def test_handoff_snapshot_counts_an_inbox_before_the_first_turn(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    transition = QuotaTransition(
        from_harness=Harness.CLAUDE_CODE,
        to_harness=Harness.CODEX,
        reason="the user requested a harness switch",
        decided_at=_NOW,
        wake=True,
    )
    request = await prepare_handoff(
        ProjectionReader(writes, now=lambda: _NOW), AGENT, transition, None
    )
    assert request.payload_json is not None
    assert "Unprocessed inbox: 1." in request.payload_json


def _quota_fallback(accounts: AccountQuotas, home: Path) -> QuotaFallback:
    async def available(_agent: UUID, _entry: QuotaFallbackEntry) -> bool:
        return True

    async def switch(
        _agent: UUID, _entry: QuotaFallbackEntry, _transition: QuotaTransition
    ) -> bool:
        return True

    async def queue_restart(
        _agent: UUID,
        _restart: PendingHarnessRestart,
        _letter: str,
        _authorize: Callable[[], None],
    ) -> None:
        return None

    return QuotaFallback(
        accounts,
        _host(home),
        lambda _agent: None,
        available,
        switch,
        _Wake().wake,
        timeline=_Wake().wake,
        pending=lambda _agent: None,
        queue_restart=queue_restart,
        current=lambda _agent: None,
        self_restart=False,
    )


@pytest.mark.parametrize("harness", list(Harness))
async def test_quota_availability_follows_adapter_kind_when_the_account_state_is_missing(
    tmp_path: Path, harness: Harness
) -> None:
    home = tmp_path.resolve()
    accounts = AccountQuotas(
        tuple(
            SubscriptionAccount(provider=provider, account=account)
            for provider in ("claude", "codex", "antigravity")
            for account in ("one", "two")
        ),
        None,
        lambda: _NOW,
        lambda: (),
    )
    entry = QuotaFallbackEntry(harness=harness, model="fixture-model")

    assert await _quota_fallback(accounts, home)._available(AGENT, entry) is (
        harness is Harness.MEIVA
    )


@pytest.mark.parametrize("harness", list(Harness))
async def test_quota_availability_rejects_an_exhausted_external_account(
    tmp_path: Path, harness: Harness
) -> None:
    home = tmp_path.resolve()
    accounts = AccountQuotas((), None, lambda: _NOW, lambda: ())
    fallback = _quota_fallback(accounts, home)
    entry = QuotaFallbackEntry(harness=harness, model="fixture-model")

    assert await fallback._available(AGENT, entry) is True
    await accounts.fault(harness, HarnessQuotaExhaustedError("fixture exhausted"))
    assert await fallback._available(AGENT, entry) is (harness is Harness.MEIVA)


async def test_quota_fault_stays_in_memory_until_reset_or_fresh_reading(tmp_path: Path) -> None:
    now = [_NOW]
    readings: list[SubscriptionBalance] = []
    account = SubscriptionAccount(provider="claude", account="fixture")
    accounts = AccountQuotas((account,), None, lambda: now[0], lambda: tuple(readings))
    harness = Harness.CLAUDE_CODE
    await accounts.fault(harness, HarnessQuotaExhaustedError("fixture exhausted"))
    assert accounts.blocked(harness)
    assert not (tmp_path / "subscription-balances").exists()
    assert not list(tmp_path.rglob("*.fault"))
    assert not AccountQuotas((account,), None, lambda: now[0], lambda: ()).blocked(harness)
    now[0] += timedelta(minutes=1)
    readings.append(
        SubscriptionBalance(
            node="mini",
            provider="claude",
            account="fixture",
            observed_at=now[0],
            expires_at=now[0] + timedelta(hours=1),
            windows=(
                SubscriptionWindow(
                    name="session",
                    remaining_percent=100,
                    resets_at=now[0] + timedelta(hours=2),
                ),
            ),
        )
    )
    state = await accounts.state(harness)
    assert state is not None and state.exhausted is None
    assert not accounts.blocked(harness)
    reset = now[0] + timedelta(hours=2)
    await accounts.fault(harness, HarnessQuotaExhaustedError("fixture exhausted", resets_at=reset))
    assert accounts.blocked(harness)
    now[0] = reset
    state = await accounts.state(harness)
    assert state is not None and state.exhausted is None
    assert not accounts.blocked(harness)


async def test_sdk_self_rows_dispatch_questions_steps_and_identity(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    aliases = index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),))
    now = datetime(2026, 12, 17, tzinfo=UTC)

    async def no_turn(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("self rows do not run a turn")

    turns = HostTurnExecutor(writes, no_turn, lambda: now)
    bridge = capability_bridge(
        state_dir=home / "state",
        local_node="mini",
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        aliases=aliases,
        turns=turns,
        clock=lambda: now,
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000017"),
    )
    notified: list[UUID] = []
    bridge.notify = notified.append
    service = bridge.capabilities

    def caller(disabled: tuple[str, ...] = ()) -> AgentCaller:
        return AgentCaller(
            AGENT,
            lambda name: name not in disabled,
            lambda: None,
            lambda _conn: None,
            nullcontext,
            workspace=home,
            alias_for=aliases.by_agent.get,
        )

    identity = await sdk_routes.dispatch(service, caller(), IdentifyCaller())
    assert identity == CallerIdentity(agent=AGENT, workspace=home, alias=42)
    body = parse_ask_items([{"title": "Which option?"}])
    asked = await sdk_routes.dispatch(
        service, caller(), AskUser(body=body, operation_key="sdk-ask")
    )
    assert isinstance(asked, QuestionsAsked) and len(asked.ids) == 1
    questions = HostQuestions(writes, lambda: now)
    assert [q.id for q in questions.read(AGENT)] == asked.ids
    closed = await sdk_routes.dispatch(service, caller(), CloseUserQuestion(id=asked.ids[0]))
    assert closed == QuestionClosed()
    assert questions.read(AGENT) == []
    missing = await sdk_routes.dispatch(service, caller(), CloseUserQuestion(id=999))
    assert missing == HostSDKRefusal(reason="question_not_found")
    updated = await sdk_routes.dispatch(
        service,
        caller(),
        SetSteps(
            goal="Ship the fix",
            steps=parse_set_steps(
                "Ship the fix", [{"title": "Phase 1", "status": "in_progress"}]
            ).steps,
            operation_key="sdk-steps",
        ),
    )
    assert isinstance(updated, StepsUpdatedResult)
    assert updated.snapshot.goal == "Ship the fix"
    snapshot = HostSteps(writes, lambda: now).read(AGENT)
    assert snapshot.goal == "Ship the fix" and snapshot.steps[0].title == "Phase 1"
    assert notified == [AGENT, AGENT, AGENT]

    for grant, request in (
        ("self.AGENT_ID", IdentifyCaller()),
        ("self.AGENT_UUID", IdentifyCaller()),
        ("ui.ask", AskUser(body=body, operation_key="sdk-ask-2")),
        ("ui.close_question", CloseUserQuestion(id=1)),
        (
            "ui.set_steps",
            SetSteps(
                goal="g",
                steps=parse_set_steps("g", [{"title": "t", "status": "pending"}]).steps,
            ),
        ),
    ):
        assert await sdk_routes.dispatch(service, caller((grant,)), request) == HostSDKRefusal(
            reason="unauthorized"
        )
