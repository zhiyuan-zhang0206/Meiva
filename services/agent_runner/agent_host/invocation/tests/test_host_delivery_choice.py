"""Delivery batching on the external CLI path: queue + steer primitives in arrival order."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import HostWake, InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.api_contracts.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import read_transaction
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_turn_types import ProjectedTurnStatus
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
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
            OriginPrincipal("operator:fixture"),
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
async def _hosted(tmp_path: Path) -> AsyncGenerator[_Host]:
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
        assert await asyncio.to_thread(host.delivery.read_reply, AGENT, only) == (
            "reply 1: Idle steer"
        )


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
        reply = await asyncio.to_thread(host.delivery.read_reply, AGENT, root_id)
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
