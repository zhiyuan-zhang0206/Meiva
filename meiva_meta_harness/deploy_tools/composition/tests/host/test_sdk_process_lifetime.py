import asyncio
import json
import os
import sqlite3
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Protocol, cast
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.ask import parse_ask_items
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelinePageV4
from base.api_contracts.conversation.user_delivery import parse_set_steps
from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.host_capability_wire import CreateSchedule
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.system_note import unwrap_system_note
from meiva.support.host_sdk import (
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
    ReadScheduleDirectory,
    ReadSelfTimeline,
    ReleaseShellSession,
    RenewShellSession,
    RestartSelf,
    SelfRestartOverlay,
    SetSteps,
    SpawnAgent,
    StepsUpdatedResult,
)
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_host,
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import ManagedBirthService
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities import sdk_routes
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.callers import AgentCaller
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    HarnessRestartTarget,
    HarnessTransition,
    PendingHarnessRestart,
    StoredRuntimePin,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    compose_handoff,
    prepare_handoff,
    record_handoff,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import provision
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.harness_restart import (
    HarnessRestarts,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import complete_codex
from meiva_meta_harness.agent_host.invocation.provider.sdk_tools import ProcessSDKRegistration
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    birth_writer,
    capability_bridge,
    fixture_numbers,
    managed_birth_state,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.domain.peer_contract.trust import AgentNumbering
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls

_NOW = datetime(2026, 12, 17, tzinfo=UTC)
_IDS = TypeAdapter(list[int])


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent in (AGENT, OTHER_AGENT)


def _host(home: Path, *, timeout_s: float = 0, peer: bool = False) -> HostLocalWrites:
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
    hosted = (AGENT, OTHER_AGENT) if peer else (AGENT,)
    writes = HostLocalWrites(node, lambda _origin, agent: agent in hosted, _Wake())
    for agent in hosted:
        (home / str(agent)).mkdir(exist_ok=True)
        writes.activate(agent)
        record_local(writes.node.host_db, writes.node.local_node, agent)
    _ = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey("node-send-v2:00000000-0000-4000-9000-00000000f01a"),
            InboxKind.USER,
            "request",
        )
    )
    return writes


@asynccontextmanager
async def _caller(path: Path, *, nested: bool) -> AsyncGenerator[asyncio.subprocess.Process]:
    """An SDK caller; nested, it runs as the child of the returned process."""
    env = {"PATH": os.defpath, "MEIVA_HOME": str(path.parent)}
    child = str(
        Path(__file__).parents[4] / "agent_host/invocation/host_runtime/tests/sdk_tool_child.py"
    )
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


def _register_process(
    sdk: HostSDKServer,
    pid: int,
    config: HostHarnessConfig,
) -> ProcessSDKRegistration:
    registration = ProcessSDKRegistration()
    registration.follow(sdk.tools(AGENT, config), pid)
    return registration


async def test_sdk_follows_the_provider_process_after_its_turn_settled(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home, peer=True)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        delivery = AgentMessageDelivery(writes)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, delivery)
        turns = RecordedTurns()
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={
                    AGENT: Harness.CLAUDE_CODE,
                    OTHER_AGENT: Harness.CLAUDE_CODE,
                },
                turns=turns,
                clock=lambda: _NOW,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000999"),
                agent_calls=AgentPeerCalls(
                    writes,
                    turns,
                    lambda: "fixture-nonce",
                    delivery=delivery,
                    projection=ProjectionReader(writes, now=lambda: _NOW),
                    learn_number=fixture_numbers(home / "state").learn,
                    read_attached_status=_no_attached_status,
                ),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        cli = await lifetime.enter_async_context(_caller(path, nested=True))
        outsider = await lifetime.enter_async_context(_caller(path, nested=False))
        registration = _register_process(sdk, cli.pid, _config(home))

        _ = await complete_codex(home, writes)

        # The provider's background process keeps the SDK registration past the turn.
        assert await _request(cli, b"identity") == str(AGENT)
        assert await _request(cli, b"set_steps") == "1"
        assert await _request(cli, b"send") == "delivered"
        assert (await _request(outsider, b"identity")).endswith("unauthorized")

        registration.close()
        assert (await _request(cli, b"identity")).endswith("unauthorized")


async def test_a_nested_harness_process_spawns_and_schedules_and_an_outsider_cannot(
    tmp_path: Path,
) -> None:
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0),))
    request, state, parent = managed_birth_state(tmp_path, numbering=numbering)
    home = request.home
    writes = birth_writer(request, state.config)
    numbers = fixture_numbers(home / "state")
    _ = provision(writes, state.config, numbers=numbers, home=home, user_home=home)

    async def noop_register(_entry: AgentConfig) -> None:
        return None

    births = ManagedBirthService(
        state, writes, numbers, lambda: _NOW, lambda: OTHER_AGENT, noop_register, asyncio.Event()
    )
    effects: tuple[HostSDKRequest, ...] = (
        SpawnAgent(harness=Harness.CODEX, model="child-model", label="worker"),
        CreateSchedule(name="nested", trigger_kind="every", message="tick", interval_seconds=60),
    )
    refused = {"result": "refused", "reason": "unauthorized"}
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_managed_births(births)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={parent.agent: parent.harness},
                turns=RecordedTurns(),
                clock=lambda: _NOW,
                allocate_uuid=lambda: OTHER_AGENT,
                numbers=numbers,
                birth_service=births,
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        # The harness process is registered; the SDK caller is the Python it started.
        harness = await lifetime.enter_async_context(_caller(path, nested=True))
        outsider = await lifetime.enter_async_context(_caller(path, nested=False))
        with sdk.register_harness_process(parent.agent, parent.workspace, harness.pid):
            for effect in effects:
                assert _reply_object(await _request(outsider, _wire(effect))) == refused
            assert not state.registry.managed_children()
            answers = [_reply_object(await _request(harness, _wire(e)))["result"] for e in effects]
            listed = await _request(harness, _wire(ReadScheduleDirectory()))
        for effect in effects:
            assert _reply_object(await _request(harness, _wire(effect))) == refused
    assert answers == ["spawned", "schedule_written"]
    assert '"nested"' in listed
    assert [born.agent for born in state.registry.managed_children()] == [OTHER_AGENT]


async def test_sdk_refuses_the_process_once_its_agent_moved(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        turns = RecordedTurns()
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: Harness.CLAUDE_CODE},
                turns=turns,
                clock=lambda: _NOW,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000999"),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        cli = await lifetime.enter_async_context(_caller(path, nested=True))
        registration = _register_process(sdk, cli.pid, _config(home))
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

    async def available(agent: UUID, entry: HarnessRestartTarget) -> bool:
        return agent == AGENT and entry.harness == target

    async def switch(agent: UUID, restart: PendingHarnessRestart) -> bool:
        assert restart.target.harness == target and queued[agent] == restart
        pins[agent] = StoredRuntimePin(
            harness=target, model=restart.target.model, transition=restart.transition
        )
        del queued[agent]
        return True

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

    restarts = HarnessRestarts(
        available=available,
        switch=switch,
        pending=queued.get,
        queue_restart=queue_restart,
        current=lambda _: origin,
        notify=_Wake().wake,
        clock=lambda: _NOW,
    )

    async def timeline(agent: UUID, request: ReadSelfTimeline) -> TimelinePageV4:
        assert agent == AGENT and request.before_seq is None
        return TimelinePageV4(
            head_seq="0",
            head_rev="0",
            items=(),
            run_status="idle",
            server_now="2026-12-21T00:00:00Z",
        )

    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        executor = RecordedTurns()
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: origin},
                turns=executor,
                clock=lambda: _NOW,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000992"),
                lifecycle=LifecycleAccess(
                    restart=restarts.request_restart,
                    timeline=timeline,
                ),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        profile = (
            _config(home) if origin is Harness.MEIVA else replace(_config(home), harness=origin)
        )
        registration = _register_process(sdk, caller.pid, profile)
        _ = lifetime.callback(registration.close)
        if origin is Harness.MEIVA:
            registration.close()
            _ = lifetime.enter_context(sdk.register_harness_process(AGENT, home, caller.pid))

        _ = await complete_codex(home, writes)
        tables_before = _tables(writes)
        assert await _request(caller, f"restart:{target.value}".encode()) == "queued"
        assert await _request(caller, b"timeline") == "0"
        assert pins == {}
        assert await restarts.admit(AGENT)
        assert queued == {}

    assert _tables(writes) == tables_before
    _verify_successor_handoff(writes, pins[AGENT].transition, origin, target)


async def test_socket_lifecycle_and_shell_rows_enforce_principal_refusals(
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

    async def timeline(agent: UUID, request: ReadSelfTimeline) -> TimelinePageV4:
        del request
        assert agent == AGENT
        return TimelinePageV4(
            head_seq="0",
            head_rev="0",
            items=(),
            run_status="idle",
            server_now="2026-12-21T00:00:00Z",
        )

    executor = RecordedTurns()
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: Harness.CLAUDE_CODE},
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
        registration = _register_process(sdk, caller.pid, config)
        registration.close()
        for request in requests:
            assert _reply_object(await _request(caller, _wire(request))) == {
                "result": "refused",
                "reason": "unauthorized",
            }, type(request).__name__
        with sdk.register_harness_process(AGENT, home, caller.pid):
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
    executor = RecordedTurns()
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: Harness.CLAUDE_CODE},
                turns=executor,
                clock=lambda: now,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000993"),
                lifecycle=LifecycleAccess(),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        _ = _register_process(sdk, caller.pid, _config(home))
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

    async def timeline(agent: UUID, request: ReadSelfTimeline) -> TimelinePageV4:
        del request
        reads.append(agent)
        record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
        return TimelinePageV4(
            head_seq="0",
            head_rev="0",
            items=(),
            run_status="idle",
            server_now="2026-12-21T00:00:00Z",
        )

    executor = RecordedTurns()
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(
            capability_bridge(
                state_dir=home / "state",
                local_node="mini",
                writes=writes,
                provider_roster={AGENT: Harness.CLAUDE_CODE},
                turns=executor,
                clock=lambda: now,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000995"),
                lifecycle=LifecycleAccess(timeline=timeline),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        _ = _register_process(sdk, caller.pid, _config(home))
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
    executor = RecordedTurns()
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
                turns=executor,
                clock=lambda: now,
                allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000996"),
            )
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        config = _config(home)
        _ = _register_process(sdk, caller.pid, config)

        async def fail_claim_after_death(request: HostSDKRequest) -> None:
            dying = await lifetime.enter_async_context(_caller(path, nested=False))
            with sdk.register_harness_process(AGENT, home, dying.pid):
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


def _verify_successor_handoff(
    writes: HostLocalWrites,
    transition: HarnessTransition | None,
    origin: Harness,
    target: Harness,
) -> None:
    assert transition is not None and transition.inbox_id is not None
    new_input = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("system"),
            OperationKey("next"),
            InboxKind.SYSTEM_NOTICE,
            "Next input",
        )
    ).receipt
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        handoff = read_inbound_fact(conn, AGENT, transition.inbox_id)
        fact = read_inbound_fact(conn, AGENT, new_input.inbox_id)
        assert conn.execute(
            "SELECT count(*) FROM host_inbox WHERE payload_json LIKE '%Goal: transfer this turn.%'"
        ).fetchone() == (1,)
    assert fact is not None and handoff is not None
    notes = compose_handoff(HarnessTurn(new_input.inbox_operation_id, (fact,), handoff=handoff))
    assert all(note.tag == "harness_switch" for note in notes)
    letter, context = (unwrap_system_note(note.text) for note in notes)
    assert letter.partition("\n\n")[2] == " \nGoal: transfer this turn. \u72b6\u6001\r\n" * 800
    assert f"Previous harness: {origin.value}. Current harness: {target.value}." in context
    assert "the Agent requested a switch at turn end" in context


def _tables(writes: HostLocalWrites) -> tuple[object, ...]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return tuple(
            conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name")
        )


async def test_handoff_snapshot_counts_an_inbox_before_the_first_turn(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    transition = HarnessTransition(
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


async def test_sdk_self_rows_dispatch_questions_steps_and_identity(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    numbers = fixture_numbers(home / "state", (AGENT, 42))
    now = datetime(2026, 12, 17, tzinfo=UTC)

    turns = RecordedTurns()
    bridge = capability_bridge(
        state_dir=home / "state",
        local_node="mini",
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        numbers=numbers,
        turns=turns,
        clock=lambda: now,
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000017"),
    )
    notified: list[UUID] = []
    bridge.notify = notified.append
    service = bridge.capabilities

    def caller() -> AgentCaller:
        return AgentCaller(
            AGENT,
            lambda: None,
            lambda _conn: None,
            nullcontext,
            workspace=home,
            alias_for=numbers.number,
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
    assert notified == [AGENT, AGENT]
