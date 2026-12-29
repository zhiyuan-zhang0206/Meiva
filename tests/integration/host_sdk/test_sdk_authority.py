import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.questions.ask import parse_ask_items
from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.agents.agent_roster import (
    AgentDirectoryQuery,
    RosterAgent,
    directory_position,
    encode_directory_cursor,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    SDK_SLOW_TIMEOUT_SECONDS,
    ClaimAlias,
    CreateSchedule,
    ManageSchedule,
    SearchMemory,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.directory import (
    ReadAgentDirectory,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.peers import (
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import (
    ReadSelfTimeline,
    RestartSelf,
    SelfRestartOverlay,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import (
    SendToAgent,
    SpawnAgent,
)
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    IdentifyCaller,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.model_usage import (
    RecordModelCall,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.questions import (
    AskUser,
    CloseUserQuestion,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.schedules import (
    ReadScheduleDetails,
    ReadScheduleDirectory,
)
from base.api_contracts.host.capabilities.host_capability_wire.operations.steps import SetSteps
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    AllocateShellSession,
    ListShellSessions,
    ReleaseShellSession,
    RenewShellSession,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.daemon.http_transport import RouteHandler
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from mmhr.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from mmhr.agent_host.invocation.external.host_projection_reads import ProjectionReader
from mmhr.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
)
from mmhr.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentSdkBinding,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedDirectory,
    RecordedSink,
    RecordedTurns,
)
from mmhr.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from mmhr.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from mmhr.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from mmhr.agent_host.invocation.host_runtime.quiesce import (
    QuiesceGate,
    quiesce_route,
)
from mmhr.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from mmhr.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from mmhr.agent_host.invocation.host_schedules import ScheduleRun
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import (
    drop_hosted,
    record_hosted,
    set_runner,
)
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from mmhr.deploy_tools.composition.tests.host.birth_fixture import (
    capability_bridge,
    fixture_fleet,
)
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from mmhr.fleet.agents.agent_calls import AgentPeerCalls
from mmhr.host.net.peer_exchange import HostQuiesceReply, PeerErrorReply
from mmhr.storage.schemas.agent import AGENT_DB


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


async def _unavailable_status(_cascade: str) -> AttachedRunStatus:
    return "unavailable"


async def _no_attached_status(_agent: UUID) -> AttachedRunStatus | None:
    return None


def _host(home: Path, *, pending: bool = True) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    (home / "run").mkdir()
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 0, Lock()
    )
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    if pending:
        _ = writes.accept(
            InboundRequest(
                AGENT,
                OriginPrincipal("user:fixture"),
                OperationKey("node-send-v2:00000000-0000-4000-a000-00000000f01b"),
                InboxKind.USER,
                "request",
            )
        )
    return writes


@asynccontextmanager
async def _tool_process(path: Path) -> AsyncGenerator[asyncio.subprocess.Process]:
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
            process.terminate()
        _ = await asyncio.wait_for(process.wait(), 5)


async def _request(process: asyncio.subprocess.Process, action: bytes) -> str:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(action + b"\n")
    await process.stdin.drain()
    line = await asyncio.wait_for(process.stdout.readline(), SDK_SLOW_TIMEOUT_SECONDS)
    return line.decode().strip()


async def _reject_unauthorized(process: asyncio.subprocess.Process, action: bytes) -> None:
    assert (await _request(process, action)).endswith("unauthorized")


async def test_node_python_spawn_reports_missing_model_before_connecting(tmp_path: Path) -> None:
    async with _tool_process(tmp_path / "absent.sock") as caller:
        result = await _request(caller, b"spawn-without-model")
    assert "config.llm_model must be explicitly provided" in result


async def test_live_sdk_lease_refuses_writes_after_handoff_and_revokes(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    turns = RecordedTurns()
    configs = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    delivery = AgentMessageDelivery(writes)
    fleet = fixture_fleet(home / "state", (AGENT, 42))
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, delivery)
        sdk.register_external_bridge(
            _sdk_test_bridge(home, writes, turns, fleet, delivery=delivery)
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        with sdk.tools(AGENT, configs).register(caller.pid):
            assert await _request(caller, b"identity") == str(AGENT)
            assert "needs text or an attached file" in await _request(caller, b"send-blank")
            drop_hosted(writes.node.host_db, AGENT)
            assert (await _request(caller, b"send")).endswith("unavailable")
        assert (await _request(caller, b"identity")).endswith("unauthorized")
    with AGENT_DB.read(home / str(AGENT) / "agent.db", timeout_s=3) as conn:
        # Only the message pending before the run is there: the refused sends wrote nothing.
        assert conn.execute("SELECT COUNT(*) FROM host_inbox").fetchone() == (1,)


def _sdk_test_bridge(
    home: Path,
    writes: HostLocalWrites,
    turns: RecordedTurns,
    fleet: FleetAliasStore,
    *,
    send_schedule_message: Callable[[UUID, str, str], None] | None = None,
    delivery: AgentMessageDelivery | None = None,
    births: ManagedBirthService | None = None,
    directory: RecordedDirectory | None = None,
) -> HostExternalMcpBridge:
    now = datetime(2026, 12, 13, tzinfo=UTC)

    projection = ProjectionReader(writes, now=lambda: now)
    agent_calls = AgentPeerCalls(
        writes,
        turns,
        lambda: "fixture-nonce",
        delivery=delivery,
        projection=projection,
        read_attached_status=_no_attached_status,
    )
    return capability_bridge(
        peer_directory=directory or RecordedDirectory(),
        state_dir=home / "state",
        local_node="mini",
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        fleet=fleet,
        turns=turns,
        clock=lambda: now,
        allocate_uuid=lambda: UUID("01900000-0000-7000-8000-000000000017"),
        birth_service=births,
        agent_calls=agent_calls,
        send_schedule_message=send_schedule_message,
        projection=projection,
    )


_AGENT_ROW_REQUESTS: tuple[HostSDKRequest, ...] = (
    ReadAgentDirectory(),
    ReadAgentStatus(target=42),
    ReadAgentLastMessage(target=42),
    SendToAgent(target=42, operation_key="k", content="hi"),
    SpawnAgent(model="m", label="worker"),
    ClaimAlias(),
    InterruptAgent(target=42, message="stop"),
    CreateSchedule(name="n", trigger_kind="every", message="m", interval_seconds=60),
    ManageSchedule(schedule_id=1, operation="cancel"),
    ReadScheduleDirectory(),
    ReadScheduleDetails(schedule_id=1),
    SearchMemory(query="CI", purpose="search"),
    IdentifyCaller(),
    AskUser(body=parse_ask_items([{"title": "q"}]), operation_key="k"),
    CloseUserQuestion(id=1),
    SetSteps(steps=[]),
    AllocateShellSession(cwd="/work", ttl_seconds=60),
    RenewShellSession(session_id=0, ttl_seconds=60),
    ReleaseShellSession(session_id=0),
    ListShellSessions(),
    RecordModelCall(
        call=CallUsage(
            call_id="call",
            inbox_id=None,
            occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
            model="deepseek-flash",
            tokens_in=1,
            tokens_out=1,
            tokens_reasoning=0,
            cache_read=None,
            cache_write_5m=0,
            cache_write_1h=0,
            cache_write_30m=0,
            cost_usd=None,
        )
    ),
    RestartSelf(
        message="m", config_overlay=SelfRestartOverlay(harness=Harness.CODEX, llm_model="m")
    ),
    ReadSelfTimeline(),
)


async def _reject_every_agent_row(caller: asyncio.subprocess.Process) -> None:
    """A process without a live registration is refused by every agent row of the table."""
    assert {type(request) for request in _AGENT_ROW_REQUESTS} == {
        operation.sdk.request
        for operation in OPERATIONS
        if isinstance(operation.sdk, AgentSdkBinding)
    }
    for request in _AGENT_ROW_REQUESTS:
        wire = request.model_dump_json().encode()
        raw = await _request(caller, b"wire:" + wire)
        refusal = HostSDKRefusal.model_validate_json(raw)
        assert refusal.reason == "unauthorized", type(request).__name__


async def test_ordinary_agent_sdk_reads_require_a_registered_process(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    turns = RecordedTurns()
    turns.active_turns[AGENT] = "background-turn"
    fleet = fixture_fleet(home / "state", (AGENT, 42))
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(
            path,
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        await _reject_unauthorized(caller, b"list")
        await _reject_unauthorized(caller, b"status")
        configs = HostHarnessConfig(
            Harness.CLAUDE_CODE,
            home,
            {"HOME": str(home)},
            Path(sys.executable),
            home,
            meiva_home=Path("/meiva-home"),
            settings=prompt_settings(),
        )
        launch = sdk.tools(AGENT, configs)
        assert launch.peer_tools == ()
        with launch.register(caller.pid):
            assert (await _request(caller, b"list")).endswith("cluster_unavailable")
            for wire in (
                b'{"action":"read_schedules"}',
                b'{"action":"read_schedule","schedule_id":1}',
            ):
                assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
                    "result": "refused",
                    "reason": "unavailable",
                }
            assert (await _request(caller, b"status")).endswith("unavailable")
            assert (await _request(caller, b"last")).endswith("unavailable")
        bridge = _sdk_test_bridge(home, writes, turns, fleet)
        sdk.register_external_bridge(bridge)
        launch = sdk.tools(AGENT, configs)
        assert launch.peer_tools == (
            "list_agents",
            "get_status",
            "get_last_message",
            "interrupt",
        )
        with launch.register(caller.pid):
            wire = b'{"action":"schedule_send","target":42,"operation_key":"k","content":"tick"}'
            assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
                "result": "refused",
                "reason": "unauthorized",
            }
            assert await _request(caller, b"status") == "running"
            assert await _request(caller, b"last") == "None"
        await _reject_every_agent_row(caller)
        with launch.register(caller.pid):
            await _assert_mounted_directory(bridge, caller)


async def test_client_owned_directory_publishes_metadata_without_status(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    _pair_directory_identity(writes)
    fleet = fixture_fleet(home / "state", (AGENT, 42))
    bridge = _sdk_test_bridge(home, writes, RecordedTurns(), fleet)
    page = await bridge.capabilities.list_agents(AgentDirectoryQuery())
    assert page.agents[0].model_dump() == {"uuid": str(AGENT), "alias": 42, "label": None}


async def _assert_mounted_directory(
    bridge: HostExternalMcpBridge, caller: asyncio.subprocess.Process
) -> None:
    await _assert_directory_socket(caller)
    _pair_directory_identity(bridge.writes)
    await _assert_directory_socket(caller)
    assert await _request(caller, b"alias-status:42") == str(AGENT)
    compact = str(AGENT).replace("-", "")
    assert await _request(caller, f"alias-status:{compact}".encode()) == str(AGENT)
    assert (await _request(caller, b"alias-status:43")).endswith("unknown_alias")
    await _assert_point_collision(bridge, caller)
    directory, node = bridge.peer_directory, bridge.writes.node
    assert isinstance(directory, RecordedDirectory)
    directory.on_read = partial(drop_hosted, node.host_db, AGENT)
    # The host is checked when a request arrives, so the one already reading still answers.
    assert await _request(caller, b"list") == "[42]"
    assert (await _request(caller, b"list")).endswith("unavailable")
    assert (await _request(caller, b"status")).endswith("unavailable")
    assert (await _request(caller, b"last")).endswith("unavailable")


def _pair_directory_identity(writes: HostLocalWrites) -> None:
    set_runner(writes.node.host_db, AGENT, Runner.BRIDGE)


async def _assert_point_collision(
    bridge: HostExternalMcpBridge, caller: asyncio.subprocess.Process
) -> None:
    directory = bridge.peer_directory
    assert isinstance(directory, RecordedDirectory)
    directory.rows = (
        RosterAgent(
            agent=OTHER_AGENT,
            alias=42,
            node="air",
            label=None,
            harness="codex",
            display_to_user=True,
            last_active_at=None,
        ),
    )
    # The number stays with the Agent this Host runs.
    assert await _request(caller, b"alias-status:42") == str(AGENT)
    assert await _request(caller, f"alias-status:{OTHER_AGENT}".encode()) == str(OTHER_AGENT)


_LATEST_CURSOR = encode_directory_cursor(
    directory_position(AGENT, datetime(2027, 1, 1, tzinfo=UTC))
)


async def _assert_directory_socket(caller: asyncio.subprocess.Process) -> None:
    assert await _request(caller, b"list") == "[42]"
    assert await _request(caller, b"list-unwrapped") == "42"
    expected = {"uuid": str(AGENT), "alias": 42, "label": None}
    for args in (
        {},
        {"display_to_user": True, "cursor": _LATEST_CURSOR, "query": " 42 ", "limit": 200},
    ):
        wire = json.dumps({"action": "read_agents", **args}).encode()
        assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
            "result": "agent_directory",
            "agents": [expected],
            "next_cursor": None,
            "total": 1,
            "unavailable_hosts": [],
        }
    assert object_of(
        json.loads, await _request(caller, b'wire:{"action":"read_agents","display_to_user":false}')
    ) == {
        "result": "agent_directory",
        "agents": [],
        "next_cursor": None,
        "total": 0,
        "unavailable_hosts": [],
    }
    for args in (
        {"cursor": "500"},
        {"cursor": 500},
        {"before_alias": 500},
        {"query": None},
        {"query": "q" * 201},
        {"limit": None},
        {"limit": 201},
        {"limit": True},
        {"limit": 0},
        {"unknown": True},
    ):
        wire = json.dumps({"action": "read_agents", **args}).encode()
        assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
            "result": "refused",
            "reason": "invalid_request",
        }


@dataclass
class _Slots:
    running: dict[int, ScheduleRun]

    def running_slot(self, pid: int) -> ScheduleRun | None:
        return self.running.get(pid)

    def workspace(self, owner: UUID) -> Path:
        return Path("/workspaces") / str(owner)


async def test_a_schedule_process_cannot_use_agent_or_schedule_features_even_with_a_bridge(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    fleet = fixture_fleet(home / "state", (AGENT, 42))
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)

    turns = RecordedTurns()
    bridge = _sdk_test_bridge(home, writes, turns, fleet)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(
            path,
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
        )
        sdk.register_external_bridge(bridge)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        sdk.register_schedule_process(caller.pid, ScheduleRun(None, 3, nominal))
        for wire in (
            b'{"action":"read_agents"}',
            b'{"action":"agent_status","target":42}',
            b'{"action":"agent_last_message","target":42}',
            b'{"action":"agent_interrupt","target":42,"message":"stop"}',
            b'{"action":"send","target":42,"operation_key":"k","content":"hi"}',
            b'{"action":"spawn","model":"m","label":"worker"}',
            b'{"action":"shell_list"}',
            b'{"action":"read_schedules"}',
            b'{"action":"read_schedule","schedule_id":1}',
        ):
            raw = await _request(caller, b"wire:" + wire)
            assert HostSDKRefusal.model_validate_json(raw).reason == "unauthorized"


async def test_a_schedule_process_messages_any_agent_only_while_the_engine_runs_its_slot(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    # 43 is an agent another host runs; asking that host finds it.
    fleet = fixture_fleet(home / "state", (AGENT, 42), (OTHER_AGENT, 43))
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    slots = _Slots({})
    sent: list[tuple[UUID, str, str]] = []

    turns = RecordedTurns()
    bridge = _sdk_test_bridge(
        home,
        writes,
        turns,
        fleet,
        send_schedule_message=lambda target, key, content: sent.append((target, key, content)),
        directory=RecordedDirectory(
            rows=(
                RosterAgent(
                    agent=OTHER_AGENT,
                    alias=43,
                    node="air",
                    label=None,
                    harness="codex",
                    display_to_user=True,
                    last_active_at=None,
                ),
            )
        ),
    )
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(
            path,
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
        )
        sdk.register_external_bridge(bridge)
        sdk.bind_schedules(slots)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        await _reject_unauthorized(caller, b"schedule-send")
        sdk.register_schedule_process(caller.pid, ScheduleRun(None, 3, nominal))
        await _reject_unauthorized(caller, b"list")
        await _reject_unauthorized(caller, b"schedule-send")
        # A refused call forgets the process; the engine registers it again on its next run.
        sdk.register_schedule_process(caller.pid, ScheduleRun(None, 3, nominal))
        slots.running[caller.pid] = ScheduleRun(None, 3, nominal)
        for wire in (
            b'{"action":"schedule_send","target":"42","operation_key":"k","content":"tick"}',
            b'{"action":"schedule_send","target":42,"operation_key":"","content":"tick"}',
            b'{"action":"schedule_send","target":42,"content":"tick"}',
        ):
            assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
                "result": "refused",
                "reason": "invalid_request",
            }
        assert object_of(
            json.loads,
            await _request(
                caller,
                b'wire:{"action":"schedule_send","target":999,"operation_key":"k","content":"tick"}',
            ),
        ) == {"result": "refused", "reason": "unknown_alias"}
        assert await _request(caller, b"schedule-send") == "delivered"
        assert await _request(caller, b"schedule-send-remote") == "delivered"
        assert [(target, content) for target, _key, content in sent] == [
            (AGENT, "tick"),
            (OTHER_AGENT, "tick"),
        ]
        assert len({key for _target, key, _content in sent}) == 2
        slots.running.clear()
        await _reject_unauthorized(caller, b"schedule-send")
        assert len(sent) == 2


async def test_the_script_of_an_agent_calls_as_its_owner_while_its_run_lasts(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    fleet = fixture_fleet(home / "state", (AGENT, 42))
    run = ScheduleRun(AGENT, 3, datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
    slots = _Slots({})
    bridge = _sdk_test_bridge(home, writes, RecordedTurns(), fleet)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_external_bridge(bridge)
        sdk.bind_schedules(slots)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        await _reject_unauthorized(caller, b"list")
        slots.running[caller.pid] = run
        sdk.register_schedule_process(caller.pid, run)
        listed = await _request(caller, b'wire:{"action":"read_schedules"}')
        assert object_of(json.loads, listed) == {"result": "schedule_directory", "rows": []}
        assert await _request(caller, b"schedule-send") == "delivered"
        sink = bridge.schedule_engine.sink
        assert isinstance(sink, RecordedSink)
        [(sender, target, key, content)] = sink.sent
        assert (sender, target, content) == (str(AGENT), AGENT, "tick")
        assert key.startswith(f"schedule:{AGENT}:3:2026-12-18T10:00:00Z:")
        slots.running.clear()
        await _reject_unauthorized(caller, b"schedule-send")


async def test_a_schedule_process_send_without_a_sink_is_unavailable(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    fleet = fixture_fleet(home / "state", (AGENT, 42))
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    slots = _Slots({})

    turns = RecordedTurns()
    bridge = _sdk_test_bridge(home, writes, turns, fleet)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(
            path,
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
        )
        sdk.register_external_bridge(bridge)
        sdk.bind_schedules(slots)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        sdk.register_schedule_process(caller.pid, ScheduleRun(None, 3, nominal))
        slots.running[caller.pid] = ScheduleRun(None, 3, nominal)
        assert object_of(
            json.loads,
            await _request(
                caller,
                b'wire:{"action":"schedule_send","target":42,"operation_key":"k","content":"tick"}',
            ),
        ) == {"result": "refused", "reason": "unavailable"}


async def test_live_sdk_set_steps_persists_reports_the_change_and_enforces_handoff(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    now = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)
    turns = RecordedTurns()
    changed: list[UUID] = []
    configs = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        Path(sys.executable),
        home,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    steps = HostSteps(writes, lambda: now)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        bridge = _sdk_test_bridge(home, writes, turns, fixture_fleet(home / "state", (AGENT, 42)))
        bridge.notify = changed.append
        sdk.register_external_bridge(bridge)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        enabled = sdk.tools(AGENT, configs)
        assert enabled.may_set_steps

        with enabled.register(caller.pid):
            assert await _request(caller, b"set_steps") == "1"
            assert changed == [AGENT]
            snap = steps.read(AGENT)
            assert snap.goal == "Ship phase 1"
            assert len(snap.steps) == 1
            assert snap.steps[0].title == "Phase 1"
            assert snap.steps[0].status == "in_progress"
            drop_hosted(writes.node.host_db, AGENT)
            assert (await _request(caller, b"set_steps")).endswith("unavailable")


def _now() -> datetime:
    return datetime(2026, 12, 17, tzinfo=UTC)


async def _call(route: RouteHandler, body: dict[str, object]) -> dict[str, object]:
    status, raw, _content_type = await route(json.dumps(body).encode())
    assert status == 200
    reply = HostQuiesceReply.model_validate_json(raw)
    payload = object_of(json.loads, raw)
    assert is_object_dict(payload)
    return reply.model_dump(mode="json")


async def test_status_only_does_not_begin_quiesce() -> None:
    gate = QuiesceGate(_now)
    payload = await _call(quiesce_route(gate, lambda: 2), {"status_only": True})
    assert payload["quiescing"] is False and payload["drained"] is False
    assert payload["running_turns"] == 2 and payload["quiesce_started_at"] is None
    assert not gate.is_quiescing()
    assert not gate.updating.is_set()


async def test_quiesce_begins_once_and_waits_for_the_running_turn() -> None:
    gate = QuiesceGate(_now)
    running = [1]
    task = asyncio.create_task(_call(quiesce_route(gate, lambda: running[0]), {"timeout_s": 5.0}))
    await asyncio.sleep(0.05)
    assert gate.is_quiescing() and gate.updating.is_set() and not task.done()
    first = gate.begin()
    running[0] = 0
    gate.notify_turn_finished()
    payload = await asyncio.wait_for(task, 2.0)
    assert payload["quiescing"] is True and payload["drained"] is True
    assert payload["quiesce_started_at"] == first.isoformat()
    assert gate.begin() == first
    gate.updating.clear()
    _ = await _call(quiesce_route(gate, lambda: 0), {})
    assert not gate.updating.is_set()


async def test_quiesce_times_out_with_a_running_turn() -> None:
    gate = QuiesceGate(_now)
    payload = await _call(quiesce_route(gate, lambda: 1), {"timeout_s": 0.05})
    assert payload["drained"] is False and payload["running_turns"] == 1


async def test_quiesce_rejects_a_malformed_body() -> None:
    route = quiesce_route(QuiesceGate(_now), lambda: 0)
    for body in (b"[1]", b"{", b'{"extra":1}', b'{"timeout_s":-1}', b'{"status_only":"yes"}'):
        status, raw, _content_type = await route(body)
        assert status == 400
        assert PeerErrorReply.model_validate_json(raw) == PeerErrorReply(
            error="invalid quiesce request"
        )
