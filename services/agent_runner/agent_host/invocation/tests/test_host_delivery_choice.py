"""The superseded turn executor keeps its per-row delivery behavior until step 9 replaces it."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.api_contracts.inbox_delivery import InboxDelivery
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _host(path: Path) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(exist_ok=True)
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _accept(writes: HostLocalWrites, text: str, delivery: InboxDelivery) -> int:
    request = InboundRequest(
        AGENT,
        OriginPrincipal("operator:fixture"),
        OperationKey(text),
        "chat",
        text,
        delivery=delivery,
    )
    return writes.accept(request).receipt.inbox_id


def _result(text: str) -> HostTurnResult:
    return HostTurnResult(
        harness="claude_code",
        session_id="delivery-session",
        provider_turn_id=text,
        evidence_ref=f"evidence-{text}",
        reply_ref=f"reply-{text}",
    )


def _now() -> datetime:
    return datetime(2026, 12, 19, tzinfo=UTC)


@pytest.mark.parametrize(
    ("delivery", "joins"),
    [
        (InboxDelivery.STEER, True),
        (InboxDelivery.QUEUE, False),
    ],
)
async def test_mid_turn_delivery_follows_the_sender_choice(
    tmp_path: Path, delivery: InboxDelivery, joins: bool
) -> None:
    writes = _host(tmp_path.resolve())
    first = _accept(writes, "running", InboxDelivery.STEER)
    started, probe, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reserved: list[int | None] = []
    attempts: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        if turn.inbound.receipt.inbox_id != first:
            return _result(f"answered {turn.inbound.receipt.inbox_id}")
        steering = turn.steering
        assert steering is not None
        started.set()
        await probe.wait()
        entry = steering.reserve()
        reserved.append(None if entry is None else entry.inbound.receipt.inbox_id)
        if entry is not None:
            key = entry.inbound.receipt.inbox_operation_id
            steering.acknowledge(key)
            steering.results[key] = _result("joined")
        release.set()
        return _result("first answer")

    turns = HostTurnExecutor(writes, execute, _now)
    wake = asyncio.Event()
    running = asyncio.create_task(turns.run_next(AGENT, wake=wake))
    await started.wait()
    second = _accept(writes, "follow-up", delivery)
    probe.set()
    await release.wait()
    root = await running
    assert root is not None and root.inbox_id == first
    assert reserved == ([second] if joins else [None])
    if joins:
        child = turns.read(AGENT, second)
        assert child is not None and child.status is HostTurnStatus.COMPLETED
        assert child.result == _result("joined")
        assert await turns.run_next(AGENT, wake=wake) is None
        assert attempts == [first]
    else:
        assert turns.read(AGENT, second) is None
        following = await turns.run_next(AGENT, wake=wake)
        assert following is not None and following.inbox_id == second
        assert following.status is HostTurnStatus.COMPLETED
        assert attempts == [first, second]


async def test_queue_delivery_when_idle_starts_the_turn(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    only = _accept(writes, "idle queue", InboxDelivery.QUEUE)
    seen: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        seen.append(turn.inbound.receipt.inbox_id)
        return _result("answered")

    turns = HostTurnExecutor(writes, execute, _now)
    settled = await turns.run_next(AGENT)
    assert settled is not None and settled.inbox_id == only
    assert settled.status is HostTurnStatus.COMPLETED
    assert seen == [only]


async def test_legacy_executor_queue_then_steer_reservation(
    tmp_path: Path,
) -> None:
    writes = _host(tmp_path.resolve())
    first = _accept(writes, "running", InboxDelivery.STEER)
    started, probe, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reserved: list[int | None] = []
    attempts: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        if turn.inbound.receipt.inbox_id != first:
            return _result(f"answered {turn.inbound.receipt.inbox_id}")
        steering = turn.steering
        assert steering is not None
        started.set()
        await probe.wait()
        entry = steering.reserve()
        reserved.append(None if entry is None else entry.inbound.receipt.inbox_id)
        if entry is not None:
            key = entry.inbound.receipt.inbox_operation_id
            steering.acknowledge(key)
            steering.results[key] = _result("joined")
        release.set()
        return _result("first answer")

    turns = HostTurnExecutor(writes, execute, _now)
    wake = asyncio.Event()
    running = asyncio.create_task(turns.run_next(AGENT, wake=wake))
    await started.wait()
    queued = _accept(writes, "queued before steer", InboxDelivery.QUEUE)
    steered = _accept(writes, "steer after queue", InboxDelivery.STEER)
    probe.set()
    await release.wait()
    root = await running
    assert root is not None and root.inbox_id == first
    assert reserved == [steered]
    child = turns.read(AGENT, steered)
    assert child is not None and child.status is HostTurnStatus.COMPLETED
    assert child.result == _result("joined")
    assert turns.read(AGENT, queued) is None
    following = await turns.run_next(AGENT, wake=wake)
    assert following is not None and following.inbox_id == queued
    assert following.status is HostTurnStatus.COMPLETED
    assert attempts == [first, queued]
    assert await turns.run_next(AGENT, wake=wake) is None


async def test_legacy_executor_steer_then_queue_reservation(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    first = _accept(writes, "running", InboxDelivery.STEER)
    started, probe, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reserved: list[int | None] = []
    attempts: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        if turn.inbound.receipt.inbox_id != first:
            return _result(f"answered {turn.inbound.receipt.inbox_id}")
        steering = turn.steering
        assert steering is not None
        started.set()
        await probe.wait()
        entry = steering.reserve()
        reserved.append(None if entry is None else entry.inbound.receipt.inbox_id)
        if entry is not None:
            key = entry.inbound.receipt.inbox_operation_id
            steering.acknowledge(key)
            steering.results[key] = _result("joined")
        release.set()
        return _result("first answer")

    turns = HostTurnExecutor(writes, execute, _now)
    wake = asyncio.Event()
    running = asyncio.create_task(turns.run_next(AGENT, wake=wake))
    await started.wait()
    steered = _accept(writes, "steer before queue", InboxDelivery.STEER)
    queued = _accept(writes, "queue after steer", InboxDelivery.QUEUE)
    probe.set()
    await release.wait()
    root = await running
    assert root is not None and root.inbox_id == first
    assert reserved == [steered]
    assert turns.read(AGENT, queued) is None
    following = await turns.run_next(AGENT, wake=wake)
    assert following is not None and following.inbox_id == queued
    assert following.status is HostTurnStatus.COMPLETED
    assert attempts == [first, queued]
    assert await turns.run_next(AGENT, wake=wake) is None


async def test_two_queued_rows_are_claimed_in_inbox_order(tmp_path: Path) -> None:
    writes = _host(tmp_path.resolve())
    first = _accept(writes, "running", InboxDelivery.STEER)
    started, release = asyncio.Event(), asyncio.Event()
    attempts: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        if turn.inbound.receipt.inbox_id == first:
            started.set()
            await release.wait()
        return _result(f"answered {turn.inbound.receipt.inbox_id}")

    turns = HostTurnExecutor(writes, execute, _now)
    running = asyncio.create_task(turns.run_next(AGENT))
    await started.wait()
    first_queue = _accept(writes, "first queued", InboxDelivery.QUEUE)
    second_queue = _accept(writes, "second queued", InboxDelivery.QUEUE)
    release.set()
    root = await running
    assert root is not None and root.inbox_id == first
    # The old executor runs waiting queue rows one per turn; step 9 batches them into one turn.
    one = await turns.run_next(AGENT)
    assert one is not None and one.inbox_id == first_queue
    assert one.status is HostTurnStatus.COMPLETED
    two = await turns.run_next(AGENT)
    assert two is not None and two.inbox_id == second_queue
    assert two.status is HostTurnStatus.COMPLETED
    assert await turns.run_next(AGENT) is None
    assert attempts == [first, first_queue, second_queue]
