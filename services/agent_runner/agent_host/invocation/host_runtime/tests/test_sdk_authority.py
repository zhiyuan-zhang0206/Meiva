import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import AttachedRunStatus, StepsUpdated, TimelineHead
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.legacy_aliases import (
    LegacyAgentAliases,
    LegacyAliasEntry,
    index_legacy_aliases,
)
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.daemon.http_transport import RouteHandler
from base.db.sqlite.write import read_transaction
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.peer_exchange import HostQuiesceReply, PeerErrorReply
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_runtime.birth import ManagedBirthService
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AgentSummaryInput,
    host_db_connection,
    read_outbox_since,
    upsert_local_agent_summary,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import (
    HostSteps,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_calls import (
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.live_chat import (
    LiveChatWatch,
)
from services.agent_runner.agent_host.invocation.host_runtime.quiesce import (
    QuiesceGate,
    quiesce_route,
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
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig

from .birth_fixture import capability_bridge
from .host_fixture import register_harness_process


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
                "chat",
                "request",
            )
        )
    return writes


async def test_empty_host_turn_scan_leaves_journal_uninitialized(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve(), pending=False)

    async def unexpected(_turn: HostTurnInput) -> HostTurnResult:
        pytest.fail("an empty inbox cannot launch work")

    turns = HostTurnExecutor(writes, unexpected, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    assert await turns.run_next(AGENT) is None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _state):
        assert (
            conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'host_turns'").fetchone() is None
        )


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
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()

    async def execute(request: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    turns = HostTurnExecutor(writes, execute, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
        configs = HostHarnessConfig(
            Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
        )
        delivery = AgentMessageDelivery(writes)
        aliases = index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),))
        async with AsyncExitStack() as lifetime:
            path = host_sdk_socket_path(home, lifetime)
            sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, delivery)
            sdk.register_external_bridge(
                _sdk_test_bridge(home, writes, turns, aliases, delivery=delivery)
            )
            _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
            caller = await lifetime.enter_async_context(_tool_process(path))
            with register_harness_process(
                sdk, claim, home, caller.pid, disabled=("agents.send_message",)
            ):
                assert await _request(caller, b"identity") == str(AGENT)
                await _reject_unauthorized(caller, b"send")
            with sdk.tools(claim, configs).register(caller.pid):
                assert await _request(caller, b"identity") == str(AGENT)
                record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
                assert (await _request(caller, b"send")).endswith("unavailable")
            assert (await _request(caller, b"identity")).endswith("unauthorized")
        with read_transaction(home / str(AGENT) / "agent.db", timeout_s=3) as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='agent_message_outbox'"
                ).fetchone()
                is None
            )
    finally:
        _ = processing.cancel()
        with pytest.raises(asyncio.CancelledError):
            _ = await processing


def _sdk_test_bridge(
    home: Path,
    writes: HostLocalWrites,
    turns: HostTurnExecutor,
    aliases: LegacyAgentAliases,
    *,
    send_schedule_message: Callable[[UUID, str, str], None] | None = None,
    steps_notify: Callable[[UUID], None] | None = None,
    delivery: AgentMessageDelivery | None = None,
    births: ManagedBirthService | None = None,
) -> HostExternalMcpBridge:
    now = datetime(2026, 12, 13, tzinfo=UTC)

    async def live_reply(
        agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        del agent, inbox_id, authorize
        return None

    projection = ProjectionReader(writes, live_reply=live_reply, now=lambda: now)
    agent_calls = AgentPeerCalls(
        writes,
        turns,
        lambda: "fixture-nonce",
        delivery=delivery,
        projection=projection,
        read_attached_status=_no_attached_status,
    )
    return capability_bridge(
        state_dir=home / "state",
        local_node="mini",
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        aliases=aliases,
        turns=turns,
        clock=lambda: now,
        allocate_uuid=lambda: UUID("01900000-0000-7000-8000-000000000017"),
        birth_service=births,
        agent_calls=agent_calls,
        send_schedule_message=send_schedule_message,
        steps_notify=steps_notify,
        projection=projection,
    )


async def _assert_peer_read_grants_before_bridge(
    sdk: HostSDKServer,
    claim: HostTurnInput,
    home: Path,
    caller: asyncio.subprocess.Process,
) -> None:
    for grant in ("agents", "agents.list_agents"):
        with register_harness_process(sdk, claim, home, caller.pid, disabled=(grant,)):
            await _reject_unauthorized(caller, b"list")
    for grant, action in (
        ("agents.get_status", b"status"),
        ("agents.get_last_message", b"last"),
    ):
        with register_harness_process(sdk, claim, home, caller.pid, disabled=(grant,)):
            await _reject_unauthorized(caller, action)


async def _assert_peer_read_grants_with_bridge(
    sdk: HostSDKServer,
    claim: HostTurnInput,
    home: Path,
    caller: asyncio.subprocess.Process,
) -> None:
    with register_harness_process(sdk, claim, home, caller.pid, disabled=("agents.get_status",)):
        await _reject_unauthorized(caller, b"status")
        assert await _request(caller, b"last") == "None"
    disabled = ("agents.get_last_message", "agents.interrupt")
    with register_harness_process(sdk, claim, home, caller.pid, disabled=disabled):
        assert await _request(caller, b"status") == "running"
        await _reject_unauthorized(caller, b"last")
        await _reject_unauthorized(caller, b"interrupt")


async def test_ordinary_agent_sdk_reads_require_live_claim_and_respect_disabled_methods(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()

    async def execute(request: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("fixture provider unexpectedly completed")

    turns = HostTurnExecutor(writes, execute, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    aliases = index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),))
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
        async with AsyncExitStack() as lifetime:
            path = host_sdk_socket_path(home, lifetime)
            sdk = HostSDKServer(
                path,
                Path(sys.executable),
                os.getpid(),
                writes,
                None,
                aliases=aliases,
            )
            _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
            caller = await lifetime.enter_async_context(_tool_process(path))
            await _reject_unauthorized(caller, b"list")
            await _reject_unauthorized(caller, b"status")
            configs = HostHarnessConfig(
                Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
            )
            launch = sdk.tools(claim, configs)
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
            await _assert_peer_read_grants_before_bridge(sdk, claim, home, caller)
            bridge = _sdk_test_bridge(home, writes, turns, aliases)
            sdk.register_external_bridge(bridge)
            launch = sdk.tools(claim, configs)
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
            await _assert_peer_read_grants_with_bridge(sdk, claim, home, caller)
            with launch.register(caller.pid):
                await _assert_mounted_directory(bridge, caller, aliases)
    finally:
        _ = processing.cancel()
        with suppress(asyncio.CancelledError):
            _ = await processing


def test_client_owned_summary_publishes_metadata_without_status(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home, pending=False)
    _pair_directory_identity(writes)
    aliases = index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),))

    async def unexpected(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("summary sync must not execute a turn")

    bridge = _sdk_test_bridge(
        home,
        writes,
        HostTurnExecutor(writes, unexpected, lambda: datetime(2026, 12, 13, tzinfo=UTC)),
        aliases,
    )
    bridge.seed_sync_state()
    with host_db_connection(bridge.host_db_path, darwin=False) as conn:
        events, _ = read_outbox_since(conn, since_seq=0)
        assert [event.kind for event in events] == ["agent_summary"]
        assert "status" not in events[0].payload()
        row = object_of(
            conn.execute("SELECT status FROM local_agent_summary WHERE agent_id=42").fetchone
        )
        assert row == (None,)


async def _assert_mounted_directory(
    bridge: HostExternalMcpBridge, caller: asyncio.subprocess.Process, aliases: LegacyAgentAliases
) -> None:
    await _assert_directory_socket(caller)
    _pair_directory_identity(bridge.writes)
    await _assert_directory_socket(caller)
    assert await _request(caller, b"alias-status:42") == str(AGENT)
    compact = str(AGENT).replace("-", "")
    assert await _request(caller, f"alias-status:{compact}".encode()) == str(AGENT)
    assert (await _request(caller, b"alias-status:43")).endswith("unknown_alias")
    await _assert_point_collision(bridge, caller)
    bridge.aliases = LegacyAgentAliases(aliases.by_alias, _HandoffOnRead(bridge.writes))
    assert (await _request(caller, b"list")).endswith("unavailable")
    assert (await _request(caller, b"list")).endswith("unavailable")
    assert (await _request(caller, b"status")).endswith("unavailable")
    assert (await _request(caller, b"last")).endswith("unavailable")


def _pair_directory_identity(writes: HostLocalWrites) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        schema = Path(__file__).resolve().parents[6] / "db" / "schema.sql"
        _ = conn.execute(schema.read_text(encoding="utf-8").split(";", 1)[0])
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            ("a" * 32, b"v" * 32, "fixture-cascade", "/fixture/transcript.jsonl"),
        )


async def _assert_point_collision(
    bridge: HostExternalMcpBridge, caller: asyncio.subprocess.Process
) -> None:
    with bridge.open_db() as conn:
        _ = upsert_local_agent_summary(
            conn, AgentSummaryInput(42, str(OTHER_AGENT), "air", bridge.now_iso())
        )
    collision = await _request(caller, b"alias-status:42")
    assert "ambiguous" in collision and str(AGENT) in collision and str(OTHER_AGENT) in collision
    assert await _request(caller, f"alias-status:{OTHER_AGENT}".encode()) == str(OTHER_AGENT)


class _HandoffOnRead(Mapping[UUID, int]):
    """Move the caller during the collector's alias lookup."""

    def __init__(self, writes: HostLocalWrites) -> None:
        self.writes = writes

    def __getitem__(self, agent: UUID) -> int:
        if agent != AGENT:
            raise KeyError(agent)
        record_host(self.writes.node.host_db, AGENT, "air", local_node=self.writes.node.local_node)
        return 42

    def __iter__(self) -> Iterator[UUID]:
        return iter((AGENT,))

    def __len__(self) -> int:
        return 1


async def _assert_directory_socket(caller: asyncio.subprocess.Process) -> None:
    assert await _request(caller, b"list") == "[42]"
    assert await _request(caller, b"list-unwrapped") == "42"
    expected = {"uuid": str(AGENT), "alias": 42, "label": None}
    for args in (
        {},
        {"display_to_user": True, "before_alias": MAX_SEQ, "query": " 42 ", "limit": 200},
    ):
        wire = json.dumps({"action": "read_agents", **args}).encode()
        assert object_of(json.loads, await _request(caller, b"wire:" + wire)) == {
            "result": "agent_directory",
            "agents": [expected],
            "next_cursor": None,
            "total": 1,
        }
    assert object_of(
        json.loads, await _request(caller, b'wire:{"action":"read_agents","display_to_user":false}')
    ) == {"result": "agent_directory", "agents": [], "next_cursor": None, "total": 0}
    for args in (
        {"before_alias": MAX_SEQ + 1},
        {"before_alias": 0},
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
    aliases = index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),))
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)

    async def unexpected(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("a schedule process cannot run a host turn")

    turns = HostTurnExecutor(writes, unexpected, lambda: nominal)
    bridge = _sdk_test_bridge(home, writes, turns, aliases)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(
            path,
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
            aliases=aliases,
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
            b'{"action":"spawn","model":"m"}',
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
    aliases = index_legacy_aliases(
        (
            LegacyAliasEntry(alias=42, agent=AGENT),
            LegacyAliasEntry(alias=43, agent=OTHER_AGENT),
        )
    )
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    slots = _Slots({})
    sent: list[tuple[UUID, str, str]] = []

    async def unexpected(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("a schedule process cannot run a host turn")

    turns = HostTurnExecutor(writes, unexpected, lambda: nominal)
    bridge = _sdk_test_bridge(
        home,
        writes,
        turns,
        aliases,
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
            aliases=aliases,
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
        assert await _request(caller, b"schedule-send") == "accepted"
        assert await _request(caller, b"schedule-send-remote") == "accepted"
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
    aliases = index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),))
    nominal = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    slots = _Slots({})

    async def unexpected(_request: HostTurnInput) -> HostTurnResult:
        raise AssertionError("a schedule process cannot run a host turn")

    turns = HostTurnExecutor(writes, unexpected, lambda: nominal)
    bridge = _sdk_test_bridge(home, writes, turns, aliases)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(
            path,
            Path(sys.executable),
            os.getpid(),
            writes,
            None,
            aliases=aliases,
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


async def test_live_sdk_set_steps_persists_notifies_watch_and_enforces_disable_and_handoff(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()

    async def execute(request: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("fixture provider unexpectedly completed")

    now = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)
    turns = HostTurnExecutor(writes, execute, lambda: now)
    watch = LiveChatWatch([AGENT], "b" * 32)
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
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
                index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),)),
                steps_notify=lambda a: watch.publish(a, StepsUpdated()),
            )
            bridge.notify = lambda a: watch.publish(a, TimelineHead())
            sdk.register_external_bridge(bridge)
            _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
            caller = await lifetime.enter_async_context(_tool_process(path))
            with register_harness_process(sdk, claim, home, caller.pid, disabled=("ui.set_steps",)):
                await _reject_unauthorized(caller, b"set_steps")
            enabled = sdk.tools(claim, configs)
            assert enabled.may_set_steps
            before = await watch.wait(AGENT, None)
            listening = asyncio.create_task(watch.wait(AGENT, before.cursor))
            await asyncio.sleep(0)
            with enabled.register(caller.pid):
                assert await _request(caller, b"set_steps") == "1"
                page = await asyncio.wait_for(listening, timeout=1)
                assert page.events == (StepsUpdated(),)
                snap = steps.read(AGENT)
                assert snap.goal == "Ship phase 1"
                assert len(snap.steps) == 1
                assert snap.steps[0].title == "Phase 1"
                assert snap.steps[0].status == "in_progress"
                record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
                assert (await _request(caller, b"set_steps")).endswith("unavailable")
    finally:
        _ = processing.cancel()
        with suppress(asyncio.CancelledError):
            _ = await processing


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
