import asyncio
import json
from asyncio import CancelledError, Event, create_task, sleep, wait_for
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.agents.incarnation.prior_messages import install_prior_chat_schema
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import TimelineHead
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.lm.harness import AssistantText
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.quiesce import QuiesceGate
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
    HostTurnGenerationMismatchError,
    HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.host_turn_store import write_work_step
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps

from ..config import ManagedBirthFacts
from ..interactions.timeline_turn import render_timeline_entry, timeline_sender_lookup
from ..peer.live_chat import LiveChatWatch
from ..peer.queue_workers import QueueWake, run_inbox
from ..routes import LocalRoutes


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _owner(directory: Path) -> HostLocalWrites:
    (directory / str(AGENT)).mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(directory, directory / "node.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    return writes


def _submit(writes: HostLocalWrites, content: str) -> int:
    key = UUID(bytes=blake2s(content.encode(), digest_size=16).digest(), version=4)
    return writes.accept(
        InboundRequest(
            AGENT,
            0,
            OriginPrincipal("operator:fixture"),
            OperationKey(f"node-send-v2:{key}"),
            "chat",
            content,
        )
    ).receipt.inbox_id


def _now() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def _reply(text: str) -> HostTurnResult:
    return HostTurnResult(
        harness="claude_code",
        session_id="test-session",
        provider_turn_id=text,
        evidence_ref=f"verified-{text}",
        reply_ref=f"reply-{text}",
    )


async def test_user_cancel_matches_only_the_explicit_claim_and_owner(tmp_path: Path) -> None:
    writes = _owner(tmp_path)
    first, queued = _submit(writes, "running"), _submit(writes, "queued")
    launched = Event()
    clean_exit = Event()
    attempts: list[int] = []

    isolations: list[UUID] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        if turn.inbound.receipt.inbox_id == queued:
            assert turn.previous is None
            return _reply("queued")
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

    turns = HostTurnExecutor(writes, execute, _now, isolate_writer=isolate)
    processing = create_task(turns.run_next(AGENT))
    _ = await launched.wait()
    with pytest.raises(HostTurnGenerationMismatchError):
        _ = turns.request_cancel(AGENT, first, generation=1)
    with pytest.raises(HostTurnNotFoundError):
        _ = turns.request_cancel(AGENT, queued, generation=0)
    request = turns.request_cancel(AGENT, first, generation=0)
    assert request.status is HostTurnStatus.RUNNING and request.cancel_requested
    assert turns.request_cancel(AGENT, first, generation=0) == request
    clean_exit.set()
    settled = await processing
    assert settled is not None and settled.cancel_requested and isolations == [AGENT]
    assert settled.status is HostTurnStatus.FAILED
    assert settled.failure_reason is HostTurnFailure.INTERRUPTED
    assert turns.request_cancel(AGENT, first, generation=0) == settled
    following = await turns.run_next(AGENT)
    assert following is not None and following.inbox_id == queued
    assert following.status is HostTurnStatus.COMPLETED and attempts == [first, queued]
    origin = signed_origin()
    writes.observe(AGENT, (origin, signed_handoff(origin, "air")))
    with pytest.raises(NotCurrentHostError):
        _ = turns.request_cancel(AGENT, first, generation=0)


async def test_operator_stop_quarantines_when_the_writer_survives(tmp_path: Path) -> None:
    writes = _owner(tmp_path)
    first, queued = _submit(writes, "running"), _submit(writes, "queued")
    launched = Event()

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        launched.set()
        _ = await Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    async def survives(_agent: UUID) -> bool:
        return False

    turns = HostTurnExecutor(writes, execute, _now, isolate_writer=survives)
    processing = create_task(turns.run_next(AGENT))
    _ = await launched.wait()
    _ = turns.request_cancel(AGENT, first, generation=0)
    settled = await processing
    assert settled is not None and settled.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert settled.failure_reason is HostTurnFailure.EXECUTION_UNCERTAIN
    assert await turns.run_next(AGENT) is None and turns.read(AGENT, queued) is None


async def test_proven_completion_wins_a_cancel_and_old_retries_leave_new_turn_alone(
    tmp_path: Path,
) -> None:
    writes = _owner(tmp_path)
    first, second = _submit(writes, "first"), _submit(writes, "second")
    first_launched, second_launched, finish_second = Event(), Event(), Event()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turn.inbound.receipt.inbox_id == first:
            first_launched.set()
            try:
                _ = await Event().wait()
            except CancelledError:
                return _reply("first")
        assert turn.previous == _reply("first")
        second_launched.set()
        _ = await finish_second.wait()
        return _reply("second")

    turns = HostTurnExecutor(writes, execute, _now)
    active = create_task(turns.run_next(AGENT))
    _ = await first_launched.wait()
    running, queued = turns.read_page(AGENT, limit=2)
    started_at = _now().isoformat()
    assert not running.work_steps and running.timing == (started_at, None)
    assert queued.timing is None
    assert turns.request_cancel(AGENT, first, generation=0).cancel_requested
    completed = await active
    assert completed is not None and completed.result == _reply("first")
    assert completed.cancel_requested and completed.status is HostTurnStatus.COMPLETED
    settled, _ = turns.read_page(AGENT, limit=2)
    assert settled.timing == (started_at, started_at)

    next_turn = create_task(turns.run_next(AGENT))
    _ = await second_launched.wait()
    assert turns.request_cancel(AGENT, first, generation=0) == completed
    finish_second.set()
    next_completed = await next_turn
    assert next_completed is not None and next_completed.inbox_id == second
    assert next_completed.status is HostTurnStatus.COMPLETED and not next_completed.cancel_requested


async def test_cold_recovery_preserves_the_request_after_lost_stop_confirmation(
    tmp_path: Path,
) -> None:
    writes = _owner(tmp_path)
    first, second = _submit(writes, "interrupted"), _submit(writes, "next")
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

    previous = HostTurnExecutor(writes, execute, _now)
    processing = create_task(previous.run_next(AGENT))
    _ = await launched.wait()
    assert previous.request_cancel(AGENT, first, generation=0).cancel_requested
    _ = await interrupted.wait()
    _ = processing.cancel()
    with pytest.raises(CancelledError):
        _ = await processing

    cold = HostTurnExecutor(writes, execute, _now)
    recovered = cold.recover(AGENT)
    assert recovered is not None and recovered.cancel_requested
    assert recovered.status is HostTurnStatus.RECONCILIATION_REQUIRED
    assert recovered.failure_reason is HostTurnFailure.DAEMON_RESTART
    assert cold.request_cancel(AGENT, first, generation=0) == recovered
    assert cold.read(AGENT, second) is None
    assert await cold.run_next(AGENT) is None


async def test_local_reconciliation_previews_then_settles_without_replay(tmp_path: Path) -> None:
    writes = _owner(tmp_path)
    first, queued = _submit(writes, "uncertain"), _submit(writes, "queued")
    attempts: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        if turn.inbound.receipt.inbox_id == first:
            raise RuntimeError("lost provider receipt")
        return _reply("later")

    turns = HostTurnExecutor(writes, execute, _now)
    fenced = await turns.run_next(AGENT)
    assert fenced is not None and fenced.status is HostTurnStatus.RECONCILIATION_REQUIRED
    session = str(UUID(int=1))

    def prove(agent: UUID, session_id: str, native_turn: str | None, key: str) -> HostTurnResult:
        assert agent == AGENT and key == fenced.inbox_operation_id
        if native_turn != "stopped":
            raise RuntimeError("no matching terminal proof")
        return _reply(native_turn).model_copy(update={"session_id": session_id})

    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("operator:fixture"),
        {},
        0,
        {},
        {},
        prove_reconciliation=prove,
    )
    route = routes.build(None)["POST", "/host-local/reconcile"]
    request = {"agent": str(AGENT), "generation": 0, "inbox_id": first, "session_id": session}
    status, _, _ = await route(json.dumps({**request, "dry_run": False}).encode())
    assert status == 409
    status, _, _ = await route(
        json.dumps(
            {**request, "generation": 1, "provider_turn_id": "stopped", "dry_run": False}
        ).encode()
    )
    assert status == 409
    request["provider_turn_id"] = "stopped"
    status, raw, _ = await route(json.dumps({**request, "dry_run": True}).encode())
    assert (status, json.loads(raw)["proven_outcome"], turns.read(AGENT, first)) == (
        200,
        "completed",
        fenced,
    )
    assert await turns.run_next(AGENT) is None
    status, raw, _ = await route(json.dumps({**request, "dry_run": False}).encode())
    assert (status, json.loads(raw)["status"]) == (200, "completed")
    settled = turns.read(AGENT, first)
    assert settled is not None and settled.publication_id is not None
    status, _, _ = await route(json.dumps({**request, "dry_run": False}).encode())
    assert status == 409
    assert turns.read(AGENT, first) == settled
    assert attempts == [first]
    assert (await turns.run_next(AGENT)) is not None
    assert attempts == [first, queued]


@pytest.mark.parametrize("fenced", [False, True])
async def test_operator_enqueue_wakes_chat_watch_behind_existing_turn(
    tmp_path: Path, fenced: bool
) -> None:
    writes = _owner(tmp_path)
    first = _submit(writes, "first")
    launched, finish = Event(), Event()
    watch = LiveChatWatch([AGENT], "a" * 32)
    watch_head = partial(publish_timeline_head, watch)

    async def execute(_: HostTurnInput) -> HostTurnResult:
        launched.set()
        await finish.wait()
        return _reply("first")

    turns = HostTurnExecutor(writes, execute, _now, on_timeline_head=watch_head)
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
            OriginPrincipal("operator:fixture"),
            {},
            0,
            {},
            {},
            watch=watch,
        )
        before = await watch.wait(AGENT, 0, None)
        listening = create_task(watch.wait(AGENT, 0, before.cursor))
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
            assert turns.request_cancel(AGENT, first, generation=0).cancel_requested
        changed = await wait_for(watch.wait(AGENT, 0, queued.cursor), timeout=1)
        assert changed.events[0] == TimelineHead()
    finally:
        finish.set()
        if not fenced:
            _ = await processing


def publish_timeline_head(watch: LiveChatWatch, agent: UUID, generation: int) -> None:
    watch.publish(agent, generation, TimelineHead())


@pytest.mark.parametrize("native_start", [True, False])
async def test_legacy_completed_turn_uses_replayed_work_and_publication_time(
    tmp_path: Path, native_start: bool
) -> None:
    writes = _owner(tmp_path)
    _ = _submit(writes, "legacy completed work")
    publication = _now() + timedelta(seconds=10)
    start = (_now() + timedelta(seconds=3)).isoformat()
    work_start = (_now() + timedelta(seconds=4)).isoformat()
    work = TimelineItem(
        item_id="thinking",
        kind="agent_reasoning",
        payload="Plan the work",
        created_at=work_start,
        ended_at=(_now() + timedelta(seconds=7)).isoformat(),
    )

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        return _reply("legacy")

    reads: list[str] = []
    checks: list[bool] = []

    def read_timestamp(_agent: UUID, _result: HostTurnResult, _key: str) -> str | None:
        reads.append("timestamp")
        return start if native_start else None

    def read_work(
        _agent: UUID, _result: HostTurnResult, _key: str
    ) -> tuple[str, tuple[TimelineItem, ...]]:
        reads.append("work")
        return "legacy reply", (work,)

    turns = HostTurnExecutor(
        writes,
        execute,
        lambda: publication,
        resolve_input_timestamp=read_timestamp,
        resolve_work_steps=read_work,
    )
    assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DELETE FROM host_turn_timing")
    (entry,) = turns.read_page(AGENT, limit=1, current_generation_only=True)
    assert entry.timing is None and not entry.work_steps and entry.may_replay_work
    received_at = _now().isoformat()
    for _ in range(2):
        rendered = await render_timeline_entry(
            turns,
            AGENT,
            replace(entry, received_at=received_at),
            OriginPrincipal("operator:fixture"),
            lambda _trust, _state: checks.append(True),
        )
        assert rendered["input_created_at"] == received_at
        assert rendered["started_at"] == (start if native_start else work_start)
        assert rendered["ended_at"] == publication.isoformat()
    assert reads == ["timestamp", "work"]
    assert len(checks) == (4 if native_start else 3)


async def test_scoped_browser_timeline_paginates_work_bytes_without_losing_turns(
    tmp_path: Path,
) -> None:
    writes = _owner(tmp_path)

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        return _reply("completed")

    work_payloads = ("small", "x" * (640 << 10), "\u754c" * 80_000, "x" * (64 << 10))
    turns = HostTurnExecutor(writes, execute, _now)
    for inbox, payload in enumerate(work_payloads, start=1):
        assert _submit(writes, f"input {inbox}") == inbox
        assert await turns.run_next(AGENT) is not None
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            assert write_work_step(
                conn, 0, inbox, TimelineItem(item_id="work", kind="code_output", payload=payload)
            )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        install_prior_chat_schema(conn)
        _ = conn.execute(
            "INSERT INTO host_prior_chat_messages "
            "(agent, generation, position, id, role, content, created_at) "
            "VALUES (?, 0, 1, ?, 'user', 'original archive', ?)",
            (str(AGENT), "1" * 64, _now().isoformat()),
        )
    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("operator:fixture"),
        {},
        0,
        {},
        {},
    )

    objects = TypeAdapter(dict[str, JsonValue])
    rows = TypeAdapter(list[dict[str, JsonValue]])
    cursor: int | None = None
    for inbox in (4, 3, 2, 1):
        request = {
            "agent": str(AGENT),
            "scope_generation": 0,
            "order": "desc",
            "limit": 32,
            "before_id": cursor,
            "before_prior_id": "latest",
        }
        status, raw, _ = await routes.apply_operator(
            "timeline", AGENT, 0, json.dumps(request).encode(), lambda _trust, _state: None
        )
        assert status == 200
        page = objects.validate_json(raw)
        (entry,) = rows.validate_python(page["entries"])
        assert entry["inbox_id"] == inbox
        (work,) = rows.validate_python(entry["work_items"])
        assert work["payload"] == work_payloads[inbox - 1]
        next_id = page["next_before_id"]
        assert next_id is None or type(next_id) is int
        cursor = next_id
        if inbox > 1:
            assert cursor == inbox and "prior_messages" not in page
        else:
            (prior,) = rows.validate_python(page["prior_messages"])
            assert cursor is None and prior["content"] == "original archive"

    _, raw, _ = await routes.read_timeline(json.dumps({"agent": str(AGENT)}).encode())
    assert [
        entry["inbox_id"] for entry in rows.validate_python(objects.validate_json(raw)["entries"])
    ] == [
        1,
        2,
        3,
        4,
    ]


async def test_scoped_timeline_reconnect_recovers_completed_progress_until_settlement(
    tmp_path: Path,
) -> None:
    writes = _owner(tmp_path)
    inbox = _submit(writes, "Start")
    recorded = Event()
    finish = Event()

    async def publish(step: TimelineItem) -> None:
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            assert write_work_step(conn, 0, inbox, step)

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        work = ProviderWorkSteps(publish, clock=_now)
        for block, text, proven in (
            ("progress", "MEIVA_DISPLAY_TO_USER\nWorking on it.", True),
            ("note", "MEIVA_HIDE_FROM_USER\nPrivate note", False),
            ("unknown", "Unmarked", True),
            ("malformed", "MEIVA_DISPLAY_TO_USERish", True),
            ("unproven", "MEIVA_DISPLAY_TO_USER\nUnproven", False),
        ):
            await work.observe(
                AssistantText("turn", text, block=block),
                ("turn", 0),
                admitted=True,
                reply_proven=proven,
            )
        recorded.set()
        _ = await finish.wait()
        return _reply("completed")

    async def resolve_reply(_agent: UUID, _result: HostTurnResult) -> str:
        return "Working on it.\n\nDone."

    turns = HostTurnExecutor(writes, execute, _now, resolve_reply=resolve_reply)
    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("operator:fixture"),
        {},
        0,
        {},
        {},
    )
    request = json.dumps({"agent": str(AGENT), "scope_generation": 0, "order": "desc"}).encode()
    objects = TypeAdapter(dict[str, JsonValue])
    rows = TypeAdapter(list[dict[str, JsonValue]])

    async def read_entry() -> dict[str, JsonValue]:
        status, raw, _ = await routes.apply_operator(
            "timeline", AGENT, 0, request, lambda _trust, _state: None
        )
        assert status == 200
        (entry,) = rows.validate_python(objects.validate_json(raw)["entries"])
        return entry

    active = create_task(turns.run_next(AGENT))
    _ = await recorded.wait()
    try:
        for _ in range(2):
            current = await read_entry()
            assert current["status"] == "running" and current["reply"] is None
            assert [
                (item["payload"], item["user_facing"])
                for item in rows.validate_python(current["work_items"])
            ] == [("Working on it.", True), ("Private note", False)]
    finally:
        finish.set()
        _ = await active

    settled = await read_entry()
    assert settled["status"] == "completed" and settled["reply"] == "Working on it.\n\nDone."
    (note,) = rows.validate_python(settled["work_items"])
    assert note["payload"] == "Private note" and note["user_facing"] is False


@pytest.mark.parametrize("label", ["Gateway Sessions", None])
async def test_timeline_wire_resolves_queued_agent_sender(
    tmp_path: Path, label: str | None
) -> None:
    writes = _owner(tmp_path)
    sender = OriginPrincipal(f"agent:{AGENT}")

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("queued sender metadata should not execute the turn")

    _ = writes.accept(
        InboundRequest(AGENT, 0, sender, OperationKey("agent-message:fixture"), "chat", "Hello")
    )
    turns = HostTurnExecutor(writes, execute, _now)
    (entry,) = turns.read_page(AGENT, limit=1)
    lookup = timeline_sender_lookup(
        (), {AGENT: ManagedBirthFacts(receipt="a" * 64, label=label, alias=9934)}, None, None
    )
    rendered = await render_timeline_entry(
        turns, AGENT, entry, OriginPrincipal("operator:fixture"), None, sender_lookup=lookup
    )
    assert rendered["status"] == "received"
    assert rendered["input_origin"] == sender.value
    assert rendered["input_sender_alias"] == "9934"
    assert rendered.get("input_sender_label") == label


def _peer_chat(writes: HostLocalWrites, text: str) -> int:
    return writes.accept(
        InboundRequest(
            AGENT, 0, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(text), "chat", text
        )
    ).receipt.inbox_id


async def _take_steered(turn: HostTurnInput) -> HostTurnInput:
    steering = turn.steering
    assert steering is not None
    while True:
        _ = await steering.wake.wait()
        steering.wake.clear()
        if entry := steering.reserve():
            steering.acknowledge(entry.inbound.receipt.inbox_operation_id)
            steering.wake.set()
            return entry


@pytest.mark.parametrize("end", ["complete", "cancel", "restart"])
async def test_owner_offers_peer_chat_while_the_first_provider_turn_is_held(
    tmp_path: Path, end: str
) -> None:
    wakes = QueueWake(asyncio.get_running_loop())
    wake, stop = wakes.register(AGENT), Event()
    owner = replace(_owner(tmp_path), waker=wakes)
    first = _submit(owner, "hold the running turn")
    started, delivered, release = Event(), Event(), Event()
    attempts: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        assert turn.steering is not None
        attempts.append(turn.inbound.receipt.inbox_id)
        started.set()
        children = [await _take_steered(turn), await _take_steered(turn)]
        delivered.set()
        _ = await release.wait()
        keys = (
            turn.inbound.receipt.inbox_operation_id,
            *(item.inbound.receipt.inbox_operation_id for item in children),
        )
        answer = _reply("one final answer").model_copy(update={"input_keys": keys})
        silent = answer.model_copy(update={"reply_ref": None})
        turn.steering.results.update({keys[0]: silent, keys[1]: silent, keys[2]: answer})
        return silent

    turns = HostTurnExecutor(owner, execute, _now)
    harness = HostHarnessAdapter({}, owner, clock=system_clock())
    worker = create_task(run_inbox(turns, harness, AGENT, wake, stop))
    try:
        async with asyncio.timeout(5):
            _ = await started.wait()
            second = _peer_chat(owner, "add a second request")
            third = _peer_chat(owner, "and one more request")
            _ = await delivered.wait()
            assert attempts == [first]
            assert await turns.run_next(AGENT) is None
            for inbox_id in (first, second, third):
                running = turns.read(AGENT, inbox_id)
                assert running is not None and running.status is HostTurnStatus.RUNNING
            stop.set()
            settled = await _end_steering_fixture(end, worker, turns, release, third)
            rows = [settled.read(AGENT, inbox_id) for inbox_id in (first, second, third)]
            assert all(row is not None for row in rows)
            assert [row.inbox_id for row in rows if row and row.publication_id] == (
                [third] if end == "complete" else []
            )
            if end == "restart":
                assert all(
                    row and row.failure_reason is HostTurnFailure.DAEMON_RESTART for row in rows
                )
    finally:
        release.set()
        stop.set()
        wake.set()
        _ = await asyncio.gather(worker, return_exceptions=True)


async def _end_steering_fixture(
    end: str, worker: asyncio.Task[None], turns: HostTurnExecutor, release: Event, latest: int
) -> HostTurnExecutor:
    if end == "restart":
        _ = worker.cancel()
        with pytest.raises(CancelledError):
            await worker
        cold = replace(turns)
        assert cold.recover(AGENT) is not None
        assert await cold.run_next(AGENT) is None
        return cold
    if end == "cancel":
        row = turns.request_cancel(AGENT, latest, generation=0)
        assert row.inbox_id == latest and row.cancel_requested
    else:
        release.set()
    await worker
    return turns


async def test_boundary_refusal_releases_the_original_receipt_for_the_next_owner_turn(
    tmp_path: Path,
) -> None:
    writes = _owner(tmp_path)
    first, second = _submit(writes, "running"), _peer_chat(writes, "arrived at the boundary")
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
        return _reply(f"answer {turn.inbound.receipt.inbox_id}")

    turns = HostTurnExecutor(writes, execute, _now)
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
    writes = _owner(tmp_path)
    first, queued = _submit(writes, "running"), _submit(writes, "queued")
    launched = Event()
    attempts: list[int] = []

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        attempts.append(turn.inbound.receipt.inbox_id)
        launched.set()
        _ = await Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    gate = QuiesceGate(_now)
    turns = HostTurnExecutor(
        writes,
        execute,
        _now,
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
