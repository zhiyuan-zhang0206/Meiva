"""Delivery batching on the external CLI path: queue + steer primitives in arrival order."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import HostWake, InboundRequest, OperationKey, OriginPrincipal
from base.agents.to_user.host_links import LinkedFilePolicy
from base.agents.to_user.host_workspace import HostWorkspaceRead
from base.api_contracts.agent_contract import Harness
from base.api_contracts.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.host_db import ensure_host_db
from services.agent_runner.agent_host.invocation.host_runtime.interactions.activity import (
    HostBalanceHandles,
    HostUsageServices,
    HostUsageSync,
    LocalHostActivity,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.usage_ledger import (
    HostUsageLedgerService,
)
from services.agent_runner.agent_host.invocation.host_runtime.routes import LocalRoutes
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    ProjectedTurnFailure,
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
    read_projection_gaps,
)

_CLI = Path(__file__).parents[1] / "provider" / "tests" / "host_claude_cli.py"


def _host(path: Path, wakes: HostWake) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, wakes)
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _config(root: Path) -> HostHarnessConfig:
    workspace, provider = root / "work", root / ".claude"
    workspace.mkdir()
    provider.mkdir()
    stub = root / "claude"
    _ = stub.write_text(f"#!{sys.executable}\n{_CLI.read_text(encoding='utf-8')}", encoding="utf-8")
    stub.chmod(0o700)
    return HostHarnessConfig(
        Harness.CLAUDE_CODE,
        workspace,
        {"HOME": str(root)},
        stub,
        provider,
        meiva_home=root / "meiva-home",
    )


class _Host:
    def __init__(
        self,
        root: Path,
        writes: HostLocalWrites,
        config: HostHarnessConfig,
        adapter: HostHarnessAdapter,
        delivery: DeliveryService,
        wake: asyncio.Event,
        stop: asyncio.Event,
        worker: asyncio.Task[None],
    ) -> None:
        self.root, self.writes, self.config = root, writes, config
        self.adapter, self.delivery = adapter, delivery
        self.wake, self.stop, self.worker = wake, stop, worker

    def accept(self, text: str, delivery: InboxDelivery = InboxDelivery.STEER) -> int:
        request = InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            "chat",
            text,
            delivery=delivery,
        )
        return self.writes.accept(request).receipt.inbox_id

    async def close(self) -> None:
        self.stop.set()
        self.wake.set()
        self.delivery.cancel_for_shutdown()
        self.worker.cancel()
        _ = await asyncio.gather(self.worker, return_exceptions=True)

    def record_text(self) -> str:
        slug = "".join(c if c.isalnum() else "-" for c in str(self.config.workspace))
        records = self.config.provider_home / "projects" / slug
        return "\n".join(path.read_text(encoding="utf-8") for path in records.glob("*.jsonl"))

    def release(self, name: str) -> None:
        slug = "".join(c if c.isalnum() else "-" for c in str(self.config.workspace))
        (self.config.provider_home / "projects" / slug / name).touch()


@asynccontextmanager
async def _hosted(
    tmp_path: Path,
    *,
    with_usage: bool = False,
) -> AsyncGenerator[_Host]:
    root = tmp_path.resolve()
    host_dir = root / "host"
    host_dir.mkdir()
    wake = asyncio.Event()
    loop = asyncio.get_running_loop()

    class _QueuedWake:
        def wake(self, agent: UUID) -> None:
            del agent
            _ = loop.call_soon_threadsafe(wake.set)

    writes = _host(host_dir, _QueuedWake())
    config = _config(root)
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    prices = PriceBook(load_archive(), {})
    observe_turn: Callable[[UUID, HostTurnRecord, Sequence[HostUsageRow]], None] | None = None
    if with_usage:
        host_db = ensure_host_db(host_dir)
        activity = LocalHostActivity(
            host_dir / "turn-activity.sqlite3", "mini", False, clock.now, host_db=host_db
        )
        activity.initialize()
        usage_sync = HostUsageSync(
            writes,
            host_db,
            "mini",
            clock.now,
            prices,
            list_agents=lambda: (AGENT,),
            darwin=False,
        )
        ledger = HostUsageLedgerService(
            writes=writes,
            now=clock.now,
            resolve_harness=lambda _agent, _harness: None,
        )
        services = HostUsageServices(
            balances=HostBalanceHandles(
                host_db=host_db,
                persist_balance=lambda _balance: None,
                local_host_balances=lambda: (),
                cluster_balances=lambda: (),
            ),
            activity=activity,
            usage_ledger=ledger,
            usage_sync=usage_sync,
            births={},
        )
        observe_turn = services.observe_delivery_turn
    delivery = DeliveryService(
        writes,
        clock,
        adapter,
        profiles=lambda _agent, harness: RecordProfile(
            harness,  # pyright: ignore[reportArgumentType]
            provider_home=config.provider_home,
            workspace=config.workspace,
        ),
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        prices=prices,
        observe_turn=observe_turn,
    )
    stop = asyncio.Event()
    async with adapter.resident_scope():
        worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
        host = _Host(root, writes, config, adapter, delivery, wake, stop, worker)
        try:
            yield host
        finally:
            await host.close()


async def _wait_turn(
    writes: HostLocalWrites, inbox_id: int, *, status: ProjectedTurnStatus | None = None
):
    for _ in range(500):
        with read_transaction(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            turn = read_projected_turn_for_inbox(conn, inbox_id)
        if turn is not None and (status is None or turn.status is status):
            return turn
        await asyncio.sleep(0.02)
    pytest.fail(f"inbox #{inbox_id} was not projected")


async def _wait_batch(writes: HostLocalWrites, members: tuple[int, ...]) -> None:
    for _ in range(500):
        with read_transaction(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            if members in read_delivery_batches(conn).values():
                return
        await asyncio.sleep(0.02)
    pytest.fail(f"batch {members} was never recorded")


async def _wait_record(host: _Host, text: str) -> None:
    for _ in range(500):
        if text in host.record_text():
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"record never contained {text!r}")


async def test_steer_while_idle_starts_the_turn(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        only = host.accept("Idle steer", InboxDelivery.STEER)
        turn = await _wait_turn(host.writes, only)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        with read_transaction(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, turn.turn_key) == (only,)
        assert await host.delivery.read_reply(AGENT, only) == "reply 1: Idle steer"


async def test_queue_then_steer_batches_both_into_the_running_turn(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        root_id = host.accept("fixture absorb next message", InboxDelivery.STEER)
        await _wait_record(host, "fixture absorb next message")
        queued = host.accept("Queued input", InboxDelivery.QUEUE)
        steered = host.accept("Steered input", InboxDelivery.STEER)
        await _wait_batch(host.writes, (queued, steered))
        turn = await _wait_turn(host.writes, steered)
        root_turn = await _wait_turn(host.writes, root_id)
        assert turn.turn_key == root_turn.turn_key
        assert turn.status is ProjectedTurnStatus.COMPLETED
        with read_transaction(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, turn.turn_key) == (root_id, queued, steered)
            batches = read_delivery_batches(conn)
        assert sorted(batches.values()) == [(root_id,), (queued, steered)]
        record = host.record_text()
        assert record.index("Queued input") < record.index("Steered input")
        reply = await host.delivery.read_reply(AGENT, root_id)
        assert reply is not None and "reply 1:" in reply


async def test_steer_then_queue_keeps_the_queue_for_the_next_turn(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        root_id = host.accept("fixture absorb next message", InboxDelivery.STEER)
        await _wait_record(host, "fixture absorb next message")
        steered = host.accept("Steered input", InboxDelivery.STEER)
        await _wait_batch(host.writes, (steered,))
        queued = host.accept("Queued input", InboxDelivery.QUEUE)
        steered_turn = await _wait_turn(host.writes, steered)
        queued_turn = await _wait_turn(host.writes, queued)
        root_turn = await _wait_turn(host.writes, root_id)
        assert steered_turn.turn_key == root_turn.turn_key
        assert queued_turn.turn_key != steered_turn.turn_key
        with read_transaction(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, steered_turn.turn_key) == (root_id, steered)
            assert read_projected_turn_inputs(conn, queued_turn.turn_key) == (queued,)
            assert sorted(read_delivery_batches(conn).values()) == [
                (root_id,),
                (steered,),
                (queued,),
            ]


async def test_two_queued_rows_start_one_next_turn_in_order(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        root_id = host.accept("fixture stream reply", InboxDelivery.STEER)
        await _wait_record(host, "fixture stream reply")
        first = host.accept("First queued", InboxDelivery.QUEUE)
        second = host.accept("Second queued", InboxDelivery.QUEUE)
        await asyncio.sleep(0.2)
        with read_transaction(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert list(read_delivery_batches(conn).values()) == [(root_id,)]
        host.release("release-stream-fixture")
        first_turn = await _wait_turn(host.writes, first)
        second_turn = await _wait_turn(host.writes, second)
        root_turn = await _wait_turn(host.writes, root_id)
        assert first_turn.turn_key == second_turn.turn_key != root_turn.turn_key
        with read_transaction(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, second_turn.turn_key) == (first, second)
            assert sorted(read_delivery_batches(conn).values()) == [
                (root_id,),
                (first, second),
            ]
        record = host.record_text()
        assert record.index("First queued") < record.index("Second queued")


@pytest.mark.parametrize("order", ["compact-first", "chat-first"])
async def test_compact_is_never_combined_with_another_pending_row(
    tmp_path: Path, order: str
) -> None:
    async with _hosted(tmp_path) as host:
        contents = (
            ("/compact", "render public fixture")
            if order == "compact-first"
            else ("render public fixture", "/compact")
        )
        first = host.accept(contents[0], InboxDelivery.QUEUE)
        second = host.accept(contents[1], InboxDelivery.QUEUE)
        host.wake.set()
        first_turn = await _wait_turn(host.writes, first)
        second_turn = await _wait_turn(host.writes, second)
        assert first_turn.turn_key != second_turn.turn_key
        with read_transaction(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            batches = read_delivery_batches(conn)
            assert set(batches.values()) == {(first,), (second,)}
            assert read_projected_turn_inputs(conn, first_turn.turn_key) == (first,)
            assert read_projected_turn_inputs(conn, second_turn.turn_key) == (second,)
        compact_id = first if contents[0] == "/compact" else second
        chat_id = second if contents[0] == "/compact" else first
        compact_turn = await _wait_turn(host.writes, compact_id)
        chat_turn = await _wait_turn(host.writes, chat_id)
        assert compact_turn.status is ProjectedTurnStatus.COMPLETED
        assert compact_turn.result is not None
        assert compact_turn.result.provider_turn_id == "compact"
        assert chat_turn.result is not None
        assert chat_turn.result.provider_turn_id != "compact"
        assert await host.delivery.read_reply(AGENT, chat_id) == "public fixture reply"


async def test_compact_waits_for_a_running_turn_and_starts_its_own_turn(
    tmp_path: Path,
) -> None:
    async with _hosted(tmp_path) as host:
        root_id = host.accept("fixture stream reply", InboxDelivery.STEER)
        await _wait_record(host, "fixture stream reply")
        compact = host.accept("/compact", InboxDelivery.STEER)
        queued = host.accept("Queued after compact", InboxDelivery.QUEUE)
        await asyncio.sleep(0.2)
        host.release("release-stream-fixture")
        root_turn = await _wait_turn(host.writes, root_id)
        assert root_turn.status is ProjectedTurnStatus.COMPLETED
        compact_turn = await _wait_turn(host.writes, compact)
        queued_turn = await _wait_turn(host.writes, queued)
        assert compact_turn.turn_key != queued_turn.turn_key
        assert compact_turn.turn_key != root_turn.turn_key
        assert compact_turn.result is not None
        assert compact_turn.result.provider_turn_id == "compact"
        with read_transaction(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, compact_turn.turn_key) == (compact,)
            assert read_projected_turn_inputs(conn, queued_turn.turn_key) == (queued,)


async def test_linked_workspace_reply_runs_through_local_routes(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        inbox_id = host.accept("See [report](report.md)")
        turn = await _wait_turn(host.writes, inbox_id)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        _ = (host.config.workspace / "report.md").write_text("linked report body", encoding="utf-8")
        routes = LocalRoutes(
            host.writes,
            host.delivery,
            {AGENT: Harness.CLAUDE_CODE},
            OriginPrincipal("user:fixture"),
            workspaces={AGENT: host.config.workspace},
            linked_files=LinkedFilePolicy(host.root, (), False),
        )
        body = (
            HostWorkspaceRead(
                agent=AGENT,
                mode="content",
                path="report.md",
                source_item_id=f"host-live:{AGENT}:0:{inbox_id}:1",
            )
            .model_dump_json()
            .encode()
        )
        status_code, response, _content_type = await routes.apply_user(
            "workspace_files", AGENT, body, lambda _state: None
        )
        assert status_code == 200
        payload = json.loads(response)
        assert payload["binary"] is False
        assert payload["content"] == "linked report body"


async def test_unreadable_record_fails_the_turn_and_records_a_gap(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        inbox_id = host.accept("fixture unreadable record")
        turn = await _wait_turn(host.writes, inbox_id, status=ProjectedTurnStatus.FAILED)
        assert turn.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
        assert turn.failure_detail is not None and "record" in turn.failure_detail.lower()
        with read_transaction(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            gaps = read_projection_gaps(
                conn, harness="claude_code", session_id=turn.result.session_id
            )
        assert gaps
        assert any(gap.source_ref.startswith(("claude:", "record:")) for gap in gaps)


async def test_delivered_turn_updates_host_usage_and_activity(tmp_path: Path) -> None:
    async with _hosted(tmp_path, with_usage=True) as host:
        inbox_id = host.accept("usage fixture")
        turn = await _wait_turn(host.writes, inbox_id)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        usage = (0, 0)
        activity = (0, 0)
        for _ in range(250):
            with read_transaction(host.writes.node.host_db, timeout_s=2) as conn:
                usage_row = object_of(
                    conn.execute(
                        "SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(request_count), 0) "
                        "FROM local_usage_hourly"
                    ).fetchone
                )
                activity_row = object_of(
                    conn.execute(
                        "SELECT COALESCE(SUM(started_count), 0), "
                        "COALESCE(SUM(completed_count), 0) FROM local_turn_activity_hourly"
                    ).fetchone
                )
            match usage_row:
                case (int() as used, int() as requests):
                    usage = (used, requests)
                case _:
                    raise AssertionError("Malformed host usage row")
            match activity_row:
                case (int() as started, int() as completed):
                    activity = (started, completed)
                case _:
                    raise AssertionError("Malformed host activity row")
            if usage[0] > 0 and activity[1] > 0:
                break
            await asyncio.sleep(0.02)
        assert usage[0] > 0 and usage[1] > 0
        assert activity[0] >= 1 and activity[1] >= 1
