import asyncio
import json
from asyncio import CancelledError, Event, create_task, sleep, wait_for
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.inbox.sqlite_store import read_inbound_fact, read_inbound_facts
from base.api_contracts.agent_contract import Harness
from base.api_contracts.inbox_delivery import InboxDelivery
from base.api_contracts.live_chat import TimelineHead
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_host
from base.lm.harness.session import BackgroundItem
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    QUOTA_RETRY_KIND,
    HarnessOutcomeStatus,
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.quiesce import QuiesceGate
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_projection import ProjectedTurnQuery
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft
from services.agent_runner.agent_host.invocation.settlement.delivery_evidence import (
    stage_quota_retry,
)

from ..interactions.timeline_turn import render_timeline_entry
from ..peer.live_chat import LiveChatWatch
from ..peer.queue_workers import QueueWake
from ..routes import LocalRoutes
from .host_fixture import fixed_now, fixed_reply, fixture_host, submit_chat


def _timeline_entries(
    turns: HostTurnExecutor,
    *,
    limit: int,
    replay_work: bool = False,
    reader: ProjectionReader | None = None,
):
    active = ProjectionReader(turns.writes, now=turns.now) if reader is None else reader
    return tuple(
        entry
        for entry in active.read_candidates(
            AGENT,
            cursor=None,
            descending=False,
            limit=limit,
            authorize=None,
            replay_work=replay_work,
        )
        if isinstance(entry, ProjectedTimelineEntry)
    )


async def test_user_cancel_matches_only_the_explicit_claim_and_host(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    first, queued = submit_chat(writes, "running"), submit_chat(writes, "queued")
    launched = Event()
    clean_exit = Event()
    attempts: list[int] = []

    isolations: list[UUID] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        if turn.inbound.receipt.inbox_id == queued:
            assert turn.previous is None
            return fixed_reply("queued")
        launched.set()
        try:
            _ = await Event().wait()
        except CancelledError:
            _ = await clean_exit.wait()
            raise
        raise AssertionError("test provider unexpectedly completed")

    async def isolate(agent: UUID) -> bool:
        isolations.append(agent)
        return True

    turns = HostTurnExecutor(writes, execute, fixed_now, isolate_writer=isolate)
    processing = create_task(turns.run_next(AGENT))
    _ = await launched.wait()
    with pytest.raises(HostTurnNotFoundError):
        _ = turns.request_cancel(AGENT, queued)
    request = turns.request_cancel(AGENT, first)
    assert request.status is HostTurnStatus.RUNNING and request.cancel_requested
    assert turns.request_cancel(AGENT, first) == request
    clean_exit.set()
    settled = await processing
    assert settled is not None and settled.cancel_requested and isolations == [AGENT]
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED
    assert turns.request_cancel(AGENT, first) == settled
    following = await turns.run_next(AGENT)
    assert following is not None and following.inbox_id == queued
    assert following.status is HostTurnStatus.COMPLETED and attempts == [first, queued]
    record_host(writes.node.host_db, AGENT, "air", local_node=writes.node.local_node)
    with pytest.raises(NotCurrentHostError):
        _ = turns.request_cancel(AGENT, first)


async def test_user_stop_quarantines_when_the_writer_survives(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    first, queued = submit_chat(writes, "running"), submit_chat(writes, "queued")
    launched = Event()

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        launched.set()
        _ = await Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    async def survives(_agent: UUID) -> bool:
        return False

    turns = HostTurnExecutor(writes, execute, fixed_now, isolate_writer=survives)
    processing = create_task(turns.run_next(AGENT))
    _ = await launched.wait()
    _ = turns.request_cancel(AGENT, first)
    settled = await processing
    assert settled is not None and settled.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert settled.failure_reason is HostTurnFailure.EXECUTION_UNCERTAIN
    assert await turns.run_next(AGENT) is None and turns.read(AGENT, queued) is None


async def test_proven_completion_wins_a_cancel_and_old_retries_leave_new_turn_alone(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    first, second = submit_chat(writes, "first"), submit_chat(writes, "second")
    first_launched, second_launched, finish_second = Event(), Event(), Event()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turn.inbound.receipt.inbox_id == first:
            first_launched.set()
            try:
                _ = await Event().wait()
            except CancelledError:
                return fixed_reply("first")
        assert turn.previous == fixed_reply("first")
        second_launched.set()
        _ = await finish_second.wait()
        return fixed_reply("second")

    turns = HostTurnExecutor(writes, execute, fixed_now)
    active = create_task(turns.run_next(AGENT))
    _ = await first_launched.wait()
    running, queued = _timeline_entries(turns, limit=2)
    started_at = fixed_now().isoformat()
    assert not running.work_steps and running.timing == (started_at, None)
    assert queued.timing is None
    assert turns.request_cancel(AGENT, first).cancel_requested
    completed = await active
    assert completed is not None and completed.result == fixed_reply("first")
    assert completed.cancel_requested and completed.status is HostTurnStatus.COMPLETED
    settled, _ = _timeline_entries(turns, limit=2)
    assert settled.timing == (started_at, started_at)

    next_turn = create_task(turns.run_next(AGENT))
    _ = await second_launched.wait()
    assert turns.request_cancel(AGENT, first) == completed
    finish_second.set()
    next_completed = await next_turn
    assert next_completed is not None and next_completed.inbox_id == second
    assert next_completed.status is HostTurnStatus.COMPLETED and not next_completed.cancel_requested


async def test_cold_recovery_preserves_the_request_after_lost_stop_confirmation(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    first, second = submit_chat(writes, "interrupted"), submit_chat(writes, "next")
    launched, interrupted = Event(), Event()

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        launched.set()
        try:
            _ = await Event().wait()
        except CancelledError:
            interrupted.set()
            _ = await Event().wait()
            raise
        raise AssertionError("test provider unexpectedly completed")

    previous = HostTurnExecutor(writes, execute, fixed_now)
    processing = create_task(previous.run_next(AGENT))
    _ = await launched.wait()
    assert previous.request_cancel(AGENT, first).cancel_requested
    _ = await interrupted.wait()
    _ = processing.cancel()
    with pytest.raises(CancelledError):
        _ = await processing

    cold = HostTurnExecutor(writes, execute, fixed_now)
    recovered = cold.recover(AGENT)
    assert recovered is not None and recovered.cancel_requested
    assert recovered.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert recovered.failure_reason is HostTurnFailure.DAEMON_RESTART
    assert cold.request_cancel(AGENT, first) == recovered
    assert cold.read(AGENT, second) is None
    assert await cold.run_next(AGENT) is None


@pytest.mark.parametrize("fenced", [False, True])
async def test_user_enqueue_wakes_chat_watch_behind_existing_turn(
    tmp_path: Path, fenced: bool
) -> None:
    writes = fixture_host(tmp_path)
    first = submit_chat(writes, "first")
    launched, finish = Event(), Event()
    watch = LiveChatWatch([AGENT], "a" * 32)
    watch_head = partial(publish_timeline_head, watch)

    async def execute(_: HostTurnInput) -> HostTurnResult:
        launched.set()
        await finish.wait()
        return fixed_reply("first")

    turns = HostTurnExecutor(writes, execute, fixed_now, on_timeline_head=watch_head)
    processing = create_task(turns.run_next(AGENT))
    _ = await launched.wait()
    if fenced:
        _ = processing.cancel()
        with pytest.raises(CancelledError):
            _ = await processing

    try:
        if fenced:
            assert turns.recover(AGENT) is not None
        routes = LocalRoutes(
            writes,
            turns,
            {AGENT: Harness.CLAUDE_CODE},
            OriginPrincipal("user:fixture"),
            projection=ProjectionReader(writes, now=fixed_now),
            watch=watch,
        )
        before = await watch.wait(AGENT, None)
        listening = create_task(watch.wait(AGENT, before.cursor))
        await sleep(0)
        body = json.dumps(
            {
                "agent": str(AGENT),
                "operation_key": "node-send-v2:0190a000-0000-4840-8b4d-71db5a30c58f",
                "content": "queued",
            }
        ).encode()
        status, response, _ = await routes.submit(body)
        assert status == 200
        receipt = json.loads(response)
        assert receipt["inserted"] is True
        assert turns.read(AGENT, receipt["inbox_id"]) is None
        queued = await wait_for(listening, timeout=1)
        assert queued.events == (TimelineHead(),)
        _, replay, _ = await routes.submit(body)
        assert json.loads(replay)["inserted"] is False

        if fenced:
            _ = turns.reconcile(AGENT, first, proven_outcome=HostTurnFailure.NOT_SUBMITTED)
        else:
            assert turns.request_cancel(AGENT, first).cancel_requested
        changed = await wait_for(watch.wait(AGENT, queued.cursor), timeout=1)
        assert changed.events[0] == TimelineHead()
    finally:
        finish.set()
        if not fenced:
            _ = await processing


def publish_timeline_head(watch: LiveChatWatch, agent: UUID) -> None:
    watch.publish(agent, TimelineHead())


@pytest.mark.parametrize("meiva_harness_start", [True, False])
async def test_legacy_completed_turn_uses_replayed_work_and_publication_time(
    tmp_path: Path, meiva_harness_start: bool
) -> None:
    writes = fixture_host(tmp_path)
    _ = submit_chat(writes, "legacy completed work")
    publication = fixed_now() + timedelta(seconds=10)
    start = (fixed_now() + timedelta(seconds=3)).isoformat()
    work_start = (fixed_now() + timedelta(seconds=4)).isoformat()
    work = TimelineItem(
        item_id="thinking",
        kind="agent_reasoning",
        payload="Plan the work",
        created_at=work_start,
        ended_at=(fixed_now() + timedelta(seconds=7)).isoformat(),
    )

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        return fixed_reply("legacy")

    reads: list[str] = []
    checks: list[bool] = []

    class _Evidence:
        def read_reply(self, query: ProjectedTurnQuery) -> str | None:
            del query
            return "legacy reply"

        def read_work(
            self, query: ProjectedTurnQuery
        ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
            reads.append("work")
            return "legacy reply", (work,)

        def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
            reads.append("timestamp")
            return start if meiva_harness_start else None

    turns = HostTurnExecutor(writes, execute, lambda: publication)
    assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DELETE FROM host_turn_timing")
        _ = conn.execute("UPDATE host_projected_turns SET started_at = NULL, ended_at = NULL")
    reader = ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _Evidence(),
        now=lambda: publication,
    )
    (entry,) = _timeline_entries(turns, limit=1, replay_work=True, reader=reader)
    assert isinstance(entry, ProjectedTimelineEntry)
    assert entry.timing is None and not entry.work_steps and entry.may_replay_work
    received_at = fixed_now().isoformat()
    for _ in range(2):
        rendered = await render_timeline_entry(
            reader,
            AGENT,
            replace(entry, received_at=received_at),
            OriginPrincipal("user:fixture"),
            lambda _state: checks.append(True),
        )
        assert rendered["input_created_at"] == received_at
        assert rendered["started_at"] == (start if meiva_harness_start else work_start)
        assert rendered["ended_at"] == publication.isoformat()
    assert reads == ["work", "timestamp", "work", "timestamp"]
    assert len(checks) == 2


def _peer_chat(writes: HostLocalWrites, text: str) -> int:
    return writes.accept(
        InboundRequest(
            AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
        )
    ).receipt.inbox_id


class _SteeringDriver:
    def __init__(
        self,
        started: Event,
        delivered: Event,
        release: Event,
        attempts: list[int],
        batches: list[tuple[int, ...]],
    ) -> None:
        self.started, self.delivered, self.release = started, delivered, release
        self.attempts, self.batches = attempts, batches
        self.interrupted = False

    async def run_turn(
        self,
        request: HarnessTurn,
        *,
        draft: VisibleDraft | None = None,
        on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
    ) -> HarnessTurnOutcome:
        del draft, on_work_step
        self.attempts.append(request.inbound.receipt.inbox_id)
        self.started.set()
        steering = request.steering
        assert steering is not None
        while True:
            await steering.wake.wait()
            steering.wake.clear()
            entry = steering.reserve()
            if entry is None:
                continue
            self.batches.append(tuple(f.receipt.inbox_id for f in entry.members))
            steering.acknowledge(entry.key)
            break
        self.delivered.set()
        await self.release.wait()
        keys = (request.key, *(key for key in (entry.key,)))
        return HarnessTurnOutcome(
            HarnessOutcomeStatus.INTERRUPTED
            if self.interrupted
            else HarnessOutcomeStatus.COMPLETED,
            "meiva",
            session_id="00000000-0000-4000-8000-000000000001",
            provider_turn_id="steering-turn",
            checkpoint_id="steering-checkpoint",
            input_keys=keys,
            detail="The turn was cancelled" if self.interrupted else None,
        )

    def interrupt(self, agent: UUID) -> bool:
        del agent
        self.interrupted = True
        self.release.set()
        return True

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        del agent
        return ()

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        del agent
        return ()


@pytest.mark.parametrize("end", ["complete", "cancel"])
async def test_host_offers_peer_chat_while_the_first_provider_turn_is_held(
    tmp_path: Path, end: str
) -> None:
    wakes = QueueWake(asyncio.get_running_loop())
    wake, stop = wakes.register(AGENT), Event()
    host = replace(fixture_host(tmp_path), waker=wakes)
    first = submit_chat(host, "hold the running turn")
    started, delivered, release = Event(), Event(), Event()
    attempts: list[int] = []
    batches: list[tuple[int, ...]] = []
    driver = _SteeringDriver(started, delivered, release, attempts, batches)
    delivery = DeliveryService(
        host,
        system_clock(),
        driver,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )
    worker = create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        async with asyncio.timeout(5):
            _ = await started.wait()
            second = _peer_chat(host, "add a second request")
            third = _peer_chat(host, "and one more request")
            _ = await delivered.wait()
            assert attempts == [first]
            assert batches == [(second, third)], "one flush sends every pending message together"
            assert delivery.running_inboxes(AGENT) == frozenset({first, second, third})
            if end == "cancel":
                record = delivery.request_cancel(AGENT, third)
                assert record.inbox_id == third and record.cancel_requested
            else:
                release.set()
            row = None
            for _ in range(200):
                with host.local_turn_transaction(AGENT, write=False) as (conn, _):
                    if conn.execute(
                        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_projected_turns'"
                    ).fetchone():
                        row = conn.execute(
                            "SELECT turn_key, status FROM host_projected_turns"
                        ).fetchone()
                if row is not None:
                    break
                await asyncio.sleep(0.02)
            assert row is not None
            turn_key, status = row
            expected = "interrupted" if end == "cancel" else "completed"
            assert status == expected
            with host.local_turn_transaction(AGENT, write=False) as (conn, _):
                members = conn.execute(
                    "SELECT inbox_id FROM host_projected_turn_inputs "
                    "WHERE turn_key = ? ORDER BY ordinal, inbox_id",
                    (turn_key,),
                ).fetchall()
            assert tuple(row[0] for row in members) == (first, second, third)
            assert delivery.running_inboxes(AGENT) == frozenset()
    finally:
        release.set()
        stop.set()
        wake.set()
        _ = await asyncio.gather(worker, return_exceptions=True)


async def test_user_routes_read_and_cancel_a_delivery_turn(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    first = submit_chat(writes, "running delivery turn")
    started, release = Event(), Event()

    class _HeldDriver:
        def __init__(self) -> None:
            self.interrupted = False

        async def run_turn(
            self,
            request: HarnessTurn,
            *,
            draft: VisibleDraft | None = None,
            on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
        ) -> HarnessTurnOutcome:
            del request, draft, on_work_step
            started.set()
            _ = await release.wait()
            return HarnessTurnOutcome(
                HarnessOutcomeStatus.INTERRUPTED
                if self.interrupted
                else HarnessOutcomeStatus.COMPLETED,
                "claude_code",
                session_id="00000000-0000-4000-8000-000000000001",
                provider_turn_id="provider-turn",
            )

        def interrupt(self, agent: UUID) -> bool:
            del agent
            self.interrupted = True
            release.set()
            return True

        def stopped_work(self, agent: UUID) -> tuple[str, ...]:
            del agent
            return ()

        def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
            del agent
            return ()

    delivery = DeliveryService(
        writes,
        system_clock(),
        _HeldDriver(),
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )
    wake, stop = Event(), Event()
    worker = create_task(delivery.run_inbox(AGENT, wake, stop))
    routes = LocalRoutes(
        writes,
        delivery,
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("user:fixture"),
        projection=ProjectionReader(writes, now=fixed_now),
    )
    try:
        wake.set()
        await wait_for(started.wait(), 5)
        status, raw, _ = await routes.read_turn(
            json.dumps({"agent": str(AGENT), "inbox_id": first}).encode()
        )
        assert status == 200
        payload = json.loads(raw)
        assert payload["status"] == "running" and payload["reply"] is None
        status, raw, _ = await routes.cancel_turn(
            json.dumps({"agent": str(AGENT), "inbox_id": str(first)}).encode()
        )
        assert status == 200
        cancelled = json.loads(raw)
        assert cancelled["cancel_requested"] is True and cancelled["status"] == "running"
        for _ in range(200):
            if delivery.running_inbox(AGENT) is None:
                break
            await sleep(0.02)
        assert delivery.running_inbox(AGENT) is None
    finally:
        release.set()
        stop.set()
        wake.set()
        _ = await asyncio.gather(worker, return_exceptions=True)


def test_quota_retry_preserves_delivery_choice(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    queued = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey("queued-input"),
            "chat",
            "queued input",
            delivery=InboxDelivery.QUEUE,
        )
    ).receipt.inbox_id
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, queued)
        assert fact is not None
        stage_quota_retry(conn, AGENT, (fact,))
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        retried = read_inbound_facts(conn, AGENT, after_id=queued, limit=10)
    assert [(fact.kind, fact.delivery) for fact in retried] == [
        (QUOTA_RETRY_KIND, InboxDelivery.QUEUE)
    ]


async def test_boundary_refusal_releases_the_original_receipt_for_the_next_host_turn(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    first, second = submit_chat(writes, "running"), _peer_chat(writes, "arrived at the boundary")
    wake = Event()
    refused: list[str] = []
    started: list[str] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        started.append(turn.inbound.receipt.inbox_operation_id)
        if turn.inbound.receipt.inbox_id == first:
            steering = turn.steering
            assert steering is not None
            entry = steering.reserve()
            assert entry is not None and entry.inbound.receipt.inbox_id == second
            key = entry.inbound.receipt.inbox_operation_id
            steering.reject(key)
            refused.append(key)
        return fixed_reply(f"answer {turn.inbound.receipt.inbox_id}")

    turns = HostTurnExecutor(writes, execute, fixed_now)
    opening = await turns.run_next(AGENT, wake=wake)
    assert opening is not None and opening.inbox_id == first
    assert turns.read(AGENT, second) is None
    following = await turns.run_next(AGENT, wake=wake)
    assert following is not None and following.inbox_id == second
    assert following.publication_id != opening.publication_id
    assert refused == started[1:]


async def test_quiesce_fences_new_claims_and_shutdown_settles_the_running_turn(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    first, queued = submit_chat(writes, "running"), submit_chat(writes, "queued")
    launched = Event()
    attempts: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        launched.set()
        _ = await Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    gate = QuiesceGate(fixed_now)
    turns = HostTurnExecutor(
        writes,
        execute,
        fixed_now,
        block_new_claims=gate.is_quiescing,
        on_turn_finished=gate.notify_turn_finished,
    )
    processing = create_task(turns.run_next(AGENT))
    _ = await launched.wait()
    assert turns.running_count == 1
    waiting = create_task(gate.wait_drained(lambda: turns.running_count, 5.0))
    gate.shutdown(turns.cancel_for_shutdown)
    assert await turns.run_next(AGENT) is None
    settled = await processing
    assert settled is not None and settled.inbox_id == first
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED
    assert await waiting is True and turns.running_count == 0
    stored = turns.read(AGENT, first)
    assert stored is not None and stored.status is HostTurnStatus.FAILED
    assert turns.read(AGENT, queued) is None and attempts == [first]
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        notes = read_inbound_facts(conn, AGENT, after_id=queued, limit=8)
    assert [(note.receipt.principal.value, note.kind) for note in notes] == [("system", "chat")]
    assert f"inbox #{first}" in notes[0].content and "will not be replayed" in notes[0].content


async def _shut_down_during_next_turn(writes: HostLocalWrites) -> int:
    """One host process: run the next turn, stop the host while it runs, return its inbox id."""
    launched = Event()

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        launched.set()
        _ = await Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    gate = QuiesceGate(fixed_now)
    turns = HostTurnExecutor(writes, execute, fixed_now, block_new_claims=gate.is_quiescing)
    processing = create_task(turns.run_next(AGENT))
    _ = await launched.wait()
    gate.shutdown(turns.cancel_for_shutdown)
    settled = await processing
    assert settled is not None and settled.failure_reason is HostTurnFailure.INTERRUPTED
    return settled.inbox_id


async def test_a_restart_that_interrupts_a_restart_note_queues_a_fresh_one_up_to_a_bound(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    work = submit_chat(writes, "long work")
    interrupted = [await _shut_down_during_next_turn(writes)]
    # The documented bound: three notes in a row for one interrupted input.
    while len(interrupted) <= 3:
        interrupted.append(await _shut_down_during_next_turn(writes))
    assert interrupted[0] == work
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, AGENT, after_id=work, limit=16)
    notes = [fact for fact in facts if fact.receipt.principal.value == "system"]
    assert [note.receipt.inbox_id for note in notes] == interrupted[1:], (
        "every interrupted note turn got the next note, and the last one got none"
    )
    for note, before in zip(notes, interrupted, strict=False):
        assert f"inbox #{before}" in note.content
    assert "itself the note of an earlier restart" not in notes[0].content
    assert all("itself the note of an earlier restart" in note.content for note in notes[1:])


# meiva:note
# Decision 2026-12-18, rule 3: once the CLI is gone, an input steered into its turn is consumed only
# if the provider record shows it. The record decides: unseen inputs are delivered again in inbox
# order, seen ones settle with their turn, and an unreadable record keeps the old settlement.
@pytest.mark.parametrize("record", ["unseen", "seen", "unreadable"])
async def test_a_shutdown_redelivers_the_steered_input_the_record_shows_unconsumed(
    tmp_path: Path, record: str
) -> None:
    writes = fixture_host(tmp_path)
    first = submit_chat(writes, "running")
    steered = _peer_chat(writes, "sent to the CLI, never echoed")
    sent, asked = Event(), list[tuple[str, ...]]()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turn.inbound.receipt.inbox_id != first:
            return fixed_reply("delivered again")
        steering = turn.steering
        assert steering is not None
        while steering.reserve() is None:
            await sleep(0.01)
        sent.set()
        _ = await Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    def consumed(
        _agent: UUID, _previous: HostTurnResult | None, keys: tuple[str, ...]
    ) -> frozenset[str] | None:
        asked.append(keys)
        answers: dict[str, frozenset[str] | None] = {
            "unseen": frozenset[str](),
            "seen": frozenset(keys),
            "unreadable": None,
        }
        return answers[record]

    turns = HostTurnExecutor(writes, execute, fixed_now, consumed_inputs=consumed)
    wake = Event()
    wake.set()
    processing = create_task(turns.run_next(AGENT, wake=wake))
    _ = await wait_for(sent.wait(), 5)
    turns.cancel_for_shutdown()
    root = await processing
    assert root is not None and root.inbox_id == first
    assert root.failure_reason is HostTurnFailure.INTERRUPTED
    assert len(asked) == 1 and len(asked[0]) == 1
    child = turns.read(AGENT, steered)
    if record == "unseen":
        assert child is None, "the reservation is released"
        again = await turns.run_next(AGENT)
        assert again is not None and again.inbox_id == steered
        assert again.status is HostTurnStatus.COMPLETED
    else:
        assert child is not None and child.status is HostTurnStatus.FAILED
        assert child.failure_reason is HostTurnFailure.INTERRUPTED
