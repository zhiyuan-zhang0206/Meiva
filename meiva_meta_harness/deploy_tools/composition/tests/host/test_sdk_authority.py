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

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.ask import parse_ask_items
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.agent_roster import (
    AgentDirectoryQuery,
    RosterAgent,
    directory_position,
    encode_directory_cursor,
)
from base.api_contracts.host.host_capability_wire import (
    CreateSchedule,
    ManageSchedule,
    ReadBornChain,
    SearchMemory,
)
from base.daemon.http_transport import RouteHandler
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva.support.host_sdk import (
    AllocateShellSession,
    AskUser,
    CloseUserQuestion,
    HostSDKRequest,
    IdentifyCaller,
    InterruptAgent,
    ListShellSessions,
    ReadAgentDirectory,
    ReadAgentLastMessage,
    ReadAgentStatus,
    ReadScheduleDetails,
    ReadScheduleDirectory,
    ReadSelfTimeline,
    ReleaseShellSession,
    RenewShellSession,
    RestartSelf,
    SelfRestartOverlay,
    SendToAgent,
    SetSteps,
    SpawnAgent,
)
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_host,
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    ManagedBirthState,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentSdkBinding,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedDirectory,
    RecordedTurns,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.agent_numbers import AgentNumbers
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from meiva_meta_harness.agent_host.invocation.host_runtime.quiesce import (
    QuiesceGate,
    quiesce_route,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    capability_bridge,
    fixture_numbers,
    fixture_registry,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls
from meiva_meta_harness.host.net.peer_exchange import HostQuiesceReply, PeerErrorReply
from meiva_meta_harness.storage.schemas.agent import AGENT_DB


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


async def _unavailable_status(_cascade: str) -> AttachedRunStatus:
    return "unavailable"


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


def _host(home: Path, *, pending: bool = True) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    (home / "run").mkdir()
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 0, Lock()
    )
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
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
        str(
            Path(__file__).parents[4] / "agent_host/invocation/host_runtime/tests/sdk_tool_child.py"
        ),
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
    line = await asyncio.wait_for(process.stdout.readline(), 8)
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
        Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
    )
    delivery = AgentMessageDelivery(writes)
    numbers = fixture_numbers(home / "state", (AGENT, 42))
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, delivery)
        sdk.register_external_bridge(
            _sdk_test_bridge(home, writes, turns, numbers, delivery=delivery)
        )
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        with sdk.tools(AGENT, configs).register(caller.pid):
            assert await _request(caller, b"identity") == str(AGENT)
            record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
            assert (await _request(caller, b"send")).endswith("unavailable")
        assert (await _request(caller, b"identity")).endswith("unauthorized")
    with AGENT_DB.read(home / str(AGENT) / "agent.db", timeout_s=3) as conn:
        # Only the message pending before the run is there: the refused sends wrote nothing.
        assert conn.execute("SELECT COUNT(*) FROM host_inbox").fetchone() == (1,)


def _sdk_test_bridge(
    home: Path,
    writes: HostLocalWrites,
    turns: RecordedTurns,
    numbers: AgentNumbers,
    *,
    send_schedule_message: Callable[[UUID, str, str], None] | None = None,
    steps_notify: Callable[[UUID], None] | None = None,
    delivery: AgentMessageDelivery | None = None,
    births: ManagedBirthService | None = None,
) -> HostExternalMcpBridge:
    now = datetime(2026, 12, 13, tzinfo=UTC)

    projection = ProjectionReader(writes, now=lambda: now)
    agent_calls = AgentPeerCalls(
        writes,
        turns,
        lambda: "fixture-nonce",
        delivery=delivery,
        projection=projection,
        learn_number=numbers.learn,
        read_attached_status=_no_attached_status,
    )
    return capability_bridge(
        peer_directory=RecordedDirectory(),
        state_dir=home / "state",
        local_node="mini",
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        numbers=numbers,
        turns=turns,
        clock=lambda: now,
        allocate_uuid=lambda: UUID("01900000-0000-7000-8000-000000000017"),
        birth_service=births,
        agent_calls=agent_calls,
        send_schedule_message=send_schedule_message,
        steps_notify=steps_notify,
        projection=projection,
    )


_AGENT_ROW_REQUESTS: tuple[HostSDKRequest, ...] = (
    ReadAgentDirectory(),
    ReadAgentStatus(target=42),
    ReadAgentLastMessage(target=42),
    SendToAgent(target=42, operation_key="k", content="hi"),
    SpawnAgent(model="m", label="worker"),
    InterruptAgent(target=42, message="stop"),
    CreateSchedule(name="n", trigger_kind="every", message="m", interval_seconds=60),
    ManageSchedule(schedule_id=1, operation="cancel"),
    ReadScheduleDirectory(),
    ReadScheduleDetails(schedule_id=1),
    SearchMemory(query="CI", purpose="search"),
    ReadBornChain(),
    IdentifyCaller(),
    AskUser(body=parse_ask_items([{"title": "q"}]), operation_key="k"),
    CloseUserQuestion(id=1),
    SetSteps(steps=[]),
    AllocateShellSession(cwd="/work", ttl_seconds=60),
    RenewShellSession(session_id=0, ttl_seconds=60),
    ReleaseShellSession(session_id=0),
    ListShellSessions(),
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
        assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
            "result": "refused",
            "reason": "unauthorized",
        }, type(request).__name__


async def test_ordinary_agent_sdk_reads_require_a_registered_process(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    turns = RecordedTurns()
    turns.active_turns[AGENT] = "background-turn"
    numbers = fixture_numbers(home / "state", (AGENT, 42))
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
            Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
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
        bridge = _sdk_test_bridge(home, writes, turns, numbers)
        sdk.register_external_bridge(bridge)
        launch = sdk.tools(AGENT, configs)
        assert launch.peer_tools == (
            "list_agents",
            "get_status",
            "get_last_message",
            "interrupt",
        )
        with launch.register(caller.pid):
            for wire in (
                b'{"action":"schedule_reserve","target":42}',
                b'{"action":"schedule_send","target":42,"ordinal":1,"content":"tick"}',
            ):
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
    numbers = fixture_numbers(home / "state", (AGENT, 42))
    bridge = _sdk_test_bridge(home, writes, RecordedTurns(), numbers)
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
    directory.on_read = partial(record_host, node.host_db, AGENT, "air", local_node=node.local_node)
    assert (await _request(caller, b"list")).endswith("unavailable")
    assert (await _request(caller, b"list")).endswith("unavailable")
    assert (await _request(caller, b"status")).endswith("unavailable")
    assert (await _request(caller, b"last")).endswith("unavailable")


def _pair_directory_identity(writes: HostLocalWrites) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")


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
    collision = await _request(caller, b"alias-status:42")
    assert "ambiguous" in collision and str(AGENT) in collision and str(OTHER_AGENT) in collision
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
    running: dict[int, tuple[int, datetime]]

    def running_slot(self, pid: int) -> tuple[int, datetime] | None:
        return self.running.get(pid)


def test_schedule_authority_requires_a_registered_capability_service(
    tmp_path: Path,
) -> None:
    writes = _host(tmp_path.resolve(), pending=False)
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    sdk = HostSDKServer(
        tmp_path / "unused.sock",
        Path(sys.executable),
        os.getpid(),
        writes,
        None,
    )
    with pytest.raises(RuntimeError, match="capability service"):
        sdk.bind_schedules(_Slots({}))
    with pytest.raises(RuntimeError, match="capability service"):
        sdk.register_schedule_process(os.getpid(), 3, nominal)


async def test_a_schedule_process_cannot_use_agent_or_schedule_features_even_with_a_bridge(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    numbers = fixture_numbers(home / "state", (AGENT, 42))
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)

    turns = RecordedTurns()
    bridge = _sdk_test_bridge(home, writes, turns, numbers)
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
        sdk.register_schedule_process(caller.pid, 3, nominal)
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
            assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
                "result": "refused",
                "reason": "unauthorized",
            }


async def test_a_schedule_process_messages_any_agent_only_while_the_engine_runs_its_slot(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    # 43 is an agent another host runs; the node outbox delivers to it there.
    numbers = fixture_numbers(home / "state", (AGENT, 42), (OTHER_AGENT, 43))
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    slots = _Slots({})
    sent: list[tuple[UUID, str, str]] = []

    turns = RecordedTurns()
    bridge = _sdk_test_bridge(
        home,
        writes,
        turns,
        numbers,
        send_schedule_message=lambda target, key, content: sent.append((target, key, content)),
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
        sdk.register_schedule_process(caller.pid, 3, nominal)
        await _reject_unauthorized(caller, b"list")
        await _reject_unauthorized(caller, b"schedule-send")
        # A refused call forgets the process; the engine registers it again on its next run.
        sdk.register_schedule_process(caller.pid, 3, nominal)
        slots.running[caller.pid] = (3, nominal)
        for wire in (
            b'{"action":"schedule_reserve","target":"42"}',
            b'{"action":"schedule_reserve","target":42,"extra":true}',
            b'{"action":"schedule_send","target":42,"ordinal":0,"content":"tick"}',
        ):
            assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
                "result": "refused",
                "reason": "invalid_request",
            }
        assert object_of(
            json.loads,
            await _request(caller, b'wire:{"action":"schedule_reserve","target":999}'),
        ) == {"result": "refused", "reason": "unknown_alias"}
        assert object_of(
            json.loads,
            await _request(
                caller,
                b'wire:{"action":"schedule_send","target":42,"ordinal":999,"content":"tick"}',
            ),
        ) == {"result": "refused", "reason": "unauthorized"}
        assert object_of(
            json.loads,
            await _request(
                caller,
                b'wire:{"action":"schedule_send","target":999,"ordinal":1,"content":"tick"}',
            ),
        ) == {"result": "refused", "reason": "unknown_alias"}
        assert object_of(
            json.loads,
            await _request(caller, b'wire:{"action":"schedule_reserve","target":42}'),
        ) == {"result": "schedule_reserved", "ordinal": 1}
        assert object_of(
            json.loads,
            await _request(
                caller,
                b'wire:{"action":"schedule_send","target":43,"ordinal":1,"content":"tick"}',
            ),
        ) == {"result": "refused", "reason": "operation_conflict"}
        assert await _request(caller, b"schedule-send") == "delivered"
        assert await _request(caller, b"schedule-send-remote") == "delivered"
        assert [(target, content) for target, _key, content in sent] == [
            (AGENT, "tick"),
            (OTHER_AGENT, "tick"),
        ]
        assert len({key for _target, key, _content in sent}) == 2
        assert object_of(
            json.loads,
            await _request(
                caller,
                b'wire:{"action":"schedule_send","target":42,"ordinal":2,"content":"other"}',
            ),
        ) == {"result": "refused", "reason": "operation_conflict"}
        slots.running.clear()
        await _reject_unauthorized(caller, b"schedule-send")
        assert len(sent) == 2


async def test_a_schedule_process_send_without_a_sink_is_unavailable(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    numbers = fixture_numbers(home / "state", (AGENT, 42))
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    slots = _Slots({})

    turns = RecordedTurns()
    bridge = _sdk_test_bridge(home, writes, turns, numbers)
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
        sdk.register_schedule_process(caller.pid, 3, nominal)
        slots.running[caller.pid] = (3, nominal)
        assert object_of(
            json.loads,
            await _request(caller, b'wire:{"action":"schedule_reserve","target":42}'),
        ) == {"result": "schedule_reserved", "ordinal": 1}
        assert object_of(
            json.loads,
            await _request(
                caller,
                b'wire:{"action":"schedule_send","target":42,"ordinal":1,"content":"tick"}',
            ),
        ) == {"result": "refused", "reason": "unavailable"}


async def test_live_sdk_set_steps_persists_notifies_watch_and_enforces_handoff(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    now = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)
    turns = RecordedTurns()
    watch = ConversationStreams()
    configs = HostHarnessConfig(
        Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
    )
    steps = HostSteps(writes, lambda: now)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        bridge = _sdk_test_bridge(
            home,
            writes,
            turns,
            fixture_numbers(home / "state", (AGENT, 42)),
            steps_notify=watch.invalidate,
        )
        bridge.notify = watch.invalidate
        sdk.register_external_bridge(bridge)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        enabled = sdk.tools(AGENT, configs)
        assert enabled.may_set_steps

        async def authorize() -> None:
            return

        frames = await lifetime.enter_async_context(watch.subscribe(AGENT, authorize))
        assert await anext(frames) == b": keepalive\n\n"
        with enabled.register(caller.pid):
            assert await _request(caller, b"set_steps") == "1"
            async with asyncio.timeout(1):
                assert b"event: resync" in await anext(frames)
            snap = steps.read(AGENT)
            assert snap.goal == "Ship phase 1"
            assert len(snap.steps) == 1
            assert snap.steps[0].title == "Phase 1"
            assert snap.steps[0].status == "in_progress"
            record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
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


async def test_spawn_without_numbering_returns_unavailable_and_logs_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    workspace = home / str(AGENT)
    config = HostConfig.model_validate(
        {
            "node": "mini",
            "cluster": CLUSTER,
            "port": 9001,
            "claude": Path("/usr/bin/false").resolve(),
            "enable_sdk": True,
            "agents": [
                AgentConfig(
                    agent=AGENT,
                    workspace=workspace,
                    activate=True,
                    host_node="mini",
                )
            ],
        }
    )

    async def noop_register(_entry: AgentConfig) -> None:
        return None

    numbers = fixture_numbers(home / "state")
    births = ManagedBirthService(
        ManagedBirthState(config, (), fixture_registry(home)),
        writes,
        numbers,
        _now,
        lambda: OTHER_AGENT,
        noop_register,
        asyncio.Event(),
    )
    bridge = _sdk_test_bridge(home, writes, RecordedTurns(), numbers, births=births)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.register_managed_births(births)
        sdk.register_external_bridge(bridge)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        with (
            sdk.register_harness_process(AGENT, workspace, caller.pid),
            caplog.at_level("WARNING"),
        ):
            raw = await _request(caller, b'wire:{"action":"spawn","model":"m","label":"worker"}')
    assert object_of(json.loads, raw) == {"result": "refused", "reason": "unavailable"}
    assert "reason=unavailable" in caplog.text
    assert "agent numbering is not configured" in caplog.text
