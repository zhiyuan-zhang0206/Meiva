# meiva:note
# Passive inbox rows must not prevent control claims or bypass non-passive FIFO input. A harness turn
# that stops without a reply (an exhausted quota, a stalled turn) hands its rows back and halts the
# agent, and a handed-back row is handed over again under a key the harness has not recorded.
# meiva:link agent/graph/docs/harness-foreground.md

import asyncio
import json
from collections.abc import Sequence
from dataclasses import replace

import psycopg
import pytest
from langgraph.runtime import Runtime
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.graph.claim.harness_turn import harness_turn_node
from agent.graph.claim.tests.harness_support import (
    FakeEngine,
    ProbeTimers,
    RuntimeFixture,
    completed,
    in_a_turn,
    input_key,
    insert_row,
    row_status,
    turn_events,
    wait_until,
    with_virtual_clock,
)
from agent.graph.claim.tests.harness_support import harness_runtime as harness_runtime
from agent.graph.claim.tests.harness_support import hosted_resources as hosted_resources
from agent.graph.claim.tests.test_harness_turn import config
from agent.llm.errors import FatalLLMStreamError, HarnessTurnHaltedError
from agent.ownership.tests.ownership_support import admit_owner, agent_row
from agent.state import AgentState
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import (
    HANDBACK_COUNT_FIELD,
    HANDED_KEYS_FIELD,
    INPUT_KEY_FIELD,
)
from base.agents.recovery.breaker import (
    HALT_REASON_QUOTA_EXHAUSTED,
    HALT_REASON_TURN_STALLED,
    SUPPRESS_REASON_PERMANENT_REJECT,
)
from base.api_contracts.agent_contract import Harness
from base.config.tests.configuration import defaults
from base.db.code_version_gate import ProcessDbGate
from base.host.env.agent_slices import AgentSlices
from base.lm.harness import (
    AssistantText,
    BridgeEvent,
    HarnessInput,
    HarnessSetupError,
    InputInContext,
    Reconciliation,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


async def test_the_claim_leaves_deliverable_rows_to_delivery_and_takes_leading_controls(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = agent_row(db_conn)
    control = insert_row(db_conn, agent_id, "resurrect", "system", "")
    chat = insert_row(db_conn, agent_id, "chat", "user", "after the control")
    later = insert_row(db_conn, agent_id, "interrupt", "user", "")
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)

    batch = await claim_inbound_batch(
        aops_pool, agent_id, deliverable_by_harness=True, incarnation=owner
    )

    assert [item.id for item in batch] == [control], "stops before the first deliverable row"
    assert [row_status(db_conn, i) for i in (chat, later)] == ["pending", "pending"]
    again = await claim_inbound_batch(
        aops_pool, agent_id, deliverable_by_harness=True, incarnation=owner
    )
    assert again == [], "the chat is next, and it is delivery's"


@pytest.mark.parametrize("kind", ["resurrect", "interrupt", "restart", "terminate"])
@pytest.mark.parametrize("note_tag", ["lifecycle_restart", "lifecycle_interrupt"])
async def test_passive_notes_do_not_block_control_claims(
    kind: str,
    note_tag: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = agent_row(db_conn)
    note = insert_row(
        db_conn,
        agent_id,
        "system_note",
        "system",
        "passive recovery note",
        payload=json.dumps({"passive": True, "note_tag": note_tag}),
    )
    control = insert_row(db_conn, agent_id, kind, "system", "")
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)
    batch = await claim_inbound_batch(
        aops_pool, agent_id, deliverable_by_harness=True, incarnation=owner
    )
    assert [item.id for item in batch] == [control]
    assert row_status(db_conn, control) == (
        "claimed" if kind in ("restart", "terminate") else "done"
    )
    assert batch[0].durable_lifecycle == (kind in ("restart", "terminate"))
    assert row_status(db_conn, note) == "pending"


async def test_harness_delivers_only_post_terminate_input(
    db_conn: psycopg.Connection, harness_runtime: RuntimeFixture
) -> None:
    agent = agent_row(db_conn)
    old = insert_row(db_conn, agent, "chat", "user", "blocked backlog")
    control = insert_row(db_conn, agent, "restart", "user", "")
    cutoff = insert_row(db_conn, agent, "terminate", "user", "")
    _ = db_conn.execute("UPDATE inbound_messages SET status='done' WHERE id=%s", (cutoff,))
    new = insert_row(db_conn, agent, "chat", "user", "new task")
    engine = FakeEngine()
    rt = harness_runtime(engine, agent_id=agent)
    _ = await harness_turn_node(AgentState(), rt, config(agent))
    [[delivered]] = engine.delivered
    assert delivered.key == input_key(new) and "blocked backlog" not in delivered.text
    assert [row_status(db_conn, i) for i in (old, control, new)] == ["pending", "pending", "done"]


async def test_passive_note_resurrect_chat_claim_leaves_delivery_pending(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = agent_row(db_conn)
    note = insert_row(
        db_conn,
        agent_id,
        "system_note",
        "system",
        "passive recovery note",
        payload='{"passive": true, "note_tag": "lifecycle_restart"}',
    )
    control = insert_row(db_conn, agent_id, "resurrect", "system", "")
    chat = insert_row(db_conn, agent_id, "chat", "user", "continue work")
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)
    batch = await claim_inbound_batch(
        aops_pool, agent_id, deliverable_by_harness=True, incarnation=owner
    )
    assert [item.id for item in batch] == [control]
    assert [row_status(db_conn, i) for i in (note, control, chat)] == ["pending", "done", "pending"]


async def test_non_passive_input_still_blocks_control_behind_a_passive_note(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    chat = insert_row(db_conn, agent_id, "chat", "user", "earlier message")
    note = insert_row(
        db_conn,
        agent_id,
        "system_note",
        "system",
        "passive recovery note",
        payload='{"passive": true, "note_tag": "lifecycle_interrupt"}',
    )
    control = insert_row(db_conn, agent_id, "resurrect", "system", "")
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)
    assert (
        await claim_inbound_batch(
            aops_pool, agent_id, deliverable_by_harness=True, incarnation=owner
        )
        == []
    )
    engine = FakeEngine()
    base = harness_runtime(engine, agent_id=agent_id)
    rt = Runtime(context=replace(base.context, original_incarnation=owner))
    await harness_turn_node(AgentState(), rt, config(agent_id))
    [[sent]] = engine.delivered
    assert sent.key == input_key(chat)
    assert "earlier message" in sent.text and "passive recovery note" in sent.text
    assert [row_status(db_conn, i) for i in (chat, note, control)] == ["done", "done", "pending"]
    batch = await claim_inbound_batch(
        aops_pool,
        agent_id,
        deliverable_by_harness=True,
        incarnation=rt.context.original_incarnation,
    )
    assert [item.id for item in batch] == [control]


def _row_meta(db: psycopg.Connection, inbound_id: int) -> tuple[dict[str, object] | None, object]:
    db.commit()
    row = db.execute(
        "SELECT payload, claimed_at FROM inbound_messages WHERE id = %s",
        (inbound_id,),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


# meiva:note
# The recovery breaker's halt and the wake window: a quota abort halts the agent and writes no window.
def _halt(db: psycopg.Connection, agent_id: int) -> tuple[object, object, object]:
    db.commit()
    row = db.execute(
        "SELECT permanent_reject_streak, last_permanent_reject_reason, wake_suppress_reason "
        "FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone()
    assert row is not None
    return row[0], row[1], row[2]


def _assert_requeued_pending(
    db: psycopg.Connection, row_ids: Sequence[int], expected_retries: int
) -> None:
    for row_id in row_ids:
        assert row_status(db, row_id) == "pending"
        payload, claimed_at = _row_meta(db, row_id)
        assert claimed_at is None
        assert payload is not None
        assert INPUT_KEY_FIELD not in payload
        assert payload[HANDBACK_COUNT_FIELD] == expected_retries


def _error_turn(
    turn_id: str,
    *,
    errors: tuple[str, ...] = (),
    api_error_status: int | None = None,
    error_code: str | None = None,
    subtype: str = "error_during_execution",
) -> TurnCompleted:
    return TurnCompleted(
        turn_id=turn_id,
        session_id=None,
        text="",
        subtype=subtype,
        is_error=True,
        interrupted=False,
        stop_reason=None,
        num_turns=1,
        duration_ms=1,
        usage=Usage(input_tokens=1, output_tokens=0),
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=(),
        api_error_status=api_error_status,
        errors=errors,
        error_code=error_code,
        generation=1,
    )


async def test_quota_abort_after_input_in_context_requeues_rows_and_halts_the_agent(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    agent_id = agent_row(db_conn)
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "please check this")
    note_id = insert_row(
        db_conn,
        agent_id,
        "system_note",
        "system",
        "note context",
        payload='{"note_tag": "sdk_hint"}',
    )
    agy_quota = (
        "Individual quota reached. Please upgrade your subscription to increase your limits. "
        "Resets in 1h24m27s."
    )

    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        keys = [item.key for item in inputs]
        return [
            TurnStarted("t1", TurnOrigin.INPUT, tuple(keys), 1),
            *(InputInContext(key, "t1", 1) for key in keys),
            _error_turn("t1", errors=(agy_quota,)),
        ]

    rt = harness_runtime(FakeEngine(script=script), agent_id=agent_id)
    with pytest.raises(HarnessTurnHaltedError) as failed:
        await harness_turn_node(AgentState(), rt, config(agent_id))

    exc = failed.value
    assert set(exc.requeued_inbound_ids) == {chat_id, note_id}
    _assert_requeued_pending(db_conn, (chat_id, note_id), expected_retries=1)
    assert _halt(db_conn, agent_id) == (1, HALT_REASON_QUOTA_EXHAUSTED, None)

    quota_logs = loguru_records.extras(event="harness_quota_exhausted", level="WARNING")
    assert len(quota_logs) == 1
    extra = quota_logs[0]
    assert extra["requeued_count"] == 2
    assert "Resets in 1h24m27s" in str(extra["reason"])


async def test_repeated_quota_abort_before_input_in_context_counts_each_attempt(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "retry me carefully")

    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        return [
            TurnStarted("t1", TurnOrigin.INPUT, tuple(item.key for item in inputs), 1),
            _error_turn(
                "t1",
                api_error_status=429,
                error_code="rate_limit",
                errors=("You've hit your usage limit",),
            ),
        ]

    keys = {1: input_key(chat_id), 2: f"{input_key(chat_id)}-handback-1"}
    for attempt in (1, 2):
        engine = FakeEngine(script=script)
        engine.records = {keys[attempt]: Reconciliation.UNKNOWN}
        base_rt = harness_runtime(engine, agent_id=agent_id)
        rt = replace(base_rt, context=replace(base_rt.context, harness=Harness.CLAUDE_CODE))

        with pytest.raises(HarnessTurnHaltedError) as failed:
            await harness_turn_node(AgentState(), rt, config(agent_id))

        assert [key for _text, key in engine.submitted] == [keys[attempt]]
        assert failed.value.reason == HALT_REASON_QUOTA_EXHAUSTED
        assert failed.value.requeued_inbound_ids == (chat_id,)
        _assert_requeued_pending(db_conn, (chat_id,), expected_retries=attempt)
        assert _halt(db_conn, agent_id) == (attempt, HALT_REASON_QUOTA_EXHAUSTED, None)


async def test_quota_abort_on_setup_error_preserves_unclaimed_deliverables(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "codex quota test")

    class QuotaSetupEngine(FakeEngine):
        async def deliver(
            self, inputs: Sequence[HarnessInput], *, compaction_note: str = ""
        ) -> None:
            self.delivered.append(list(inputs))
            raise HarnessSetupError("429 Too Many Requests: Try again in 45s")

    engine = QuotaSetupEngine(script=lambda _inputs: [])
    engine.records = {input_key(chat_id): Reconciliation.NOT_FOUND}
    base_rt = harness_runtime(engine, agent_id=agent_id)
    rt = replace(base_rt, context=replace(base_rt.context, harness=Harness.CODEX))

    with pytest.raises(HarnessTurnHaltedError) as failed:
        await harness_turn_node(AgentState(), rt, config(agent_id))

    assert failed.value.requeued_inbound_ids == (chat_id,)
    assert row_status(db_conn, chat_id) == "pending"
    assert _halt(db_conn, agent_id) == (1, HALT_REASON_QUOTA_EXHAUSTED, None)


async def test_quota_abort_only_requeues_failed_turn_after_earlier_turn_succeeded(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    row1 = insert_row(db_conn, agent_id, "chat", "user", "turn one succeeds")
    row2_holder: list[int] = []

    class TwoTurnEngine(FakeEngine):
        async def deliver(
            self, inputs: Sequence[HarnessInput], *, compaction_note: str = ""
        ) -> None:
            self.delivered.append(list(inputs))
            keys = [item.key for item in inputs]
            if len(self.delivered) == 1:
                self.emit(
                    TurnStarted("t1", TurnOrigin.INPUT, tuple(keys), 1),
                    *(InputInContext(key, "t1", 1) for key in keys),
                    TextDelta("t1", "MEIVA_DISPLAY_TO_USER\nturn one complete"),
                    completed("t1", "MEIVA_DISPLAY_TO_USER\nturn one complete"),
                )
                await wait_until(lambda: row_status(db_conn, row1) == "done", "first row committed")
                row2_holder.append(
                    insert_row(db_conn, agent_id, "chat", "user", "turn two hits quota")
                )
            else:
                self.emit(
                    TurnStarted("t2", TurnOrigin.INPUT, tuple(keys), 1),
                    *(InputInContext(key, "t2", 1) for key in keys),
                    _error_turn("t2", errors=("Rate limit exceeded. Resets in 0s.",)),
                )

    engine = TwoTurnEngine()
    rt = harness_runtime(engine, agent_id=agent_id)
    with pytest.raises(HarnessTurnHaltedError) as failed:
        await asyncio.wait_for(harness_turn_node(AgentState(), rt, config(agent_id)), 20)

    assert failed.value.requeued_inbound_ids == (row2_holder[0],)
    assert row_status(db_conn, row1) == "done"
    assert row_status(db_conn, row2_holder[0]) == "pending"


async def test_non_quota_error_after_input_in_context_stays_done_and_raises_fatal(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "server crash test")

    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        keys = [item.key for item in inputs]
        return [
            TurnStarted("t1", TurnOrigin.INPUT, tuple(keys), 1),
            *(InputInContext(key, "t1", 1) for key in keys),
            _error_turn("t1", api_error_status=500, errors=("internal server error",)),
        ]

    rt = harness_runtime(FakeEngine(script=script), agent_id=agent_id)
    with pytest.raises(FatalLLMStreamError) as failed:
        await harness_turn_node(AgentState(), rt, config(agent_id))

    assert not isinstance(failed.value, HarnessTurnHaltedError)
    assert row_status(db_conn, chat_id) == "done"
    assert _halt(db_conn, agent_id) == (0, None, None)


async def test_quota_abort_adds_to_an_active_permanent_reject_halt_and_keeps_its_window(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "billed account quota fallback")

    # meiva:note
    # reserve_head_batch clears wake_suppressed_until if allowed at admission, so simulate a
    # permanent provider rejection stamped mid-turn before the quota abort settles: the quota abort
    # extends the same halt and leaves the breaker's own window alone.
    class ConcurrentRejectEngine(FakeEngine):
        async def deliver(
            self, inputs: Sequence[HarnessInput], *, compaction_note: str = ""
        ) -> None:
            await super().deliver(inputs, compaction_note=compaction_note)
            db_conn.execute(
                "UPDATE agents_meta SET wake_suppress_reason = %s, "
                "wake_suppressed_until = now() + interval '365 days', "
                "permanent_reject_streak = 1 WHERE id = %s",
                (SUPPRESS_REASON_PERMANENT_REJECT, agent_id),
            )
            db_conn.commit()

    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        keys = [item.key for item in inputs]
        return [
            TurnStarted("t1", TurnOrigin.INPUT, tuple(keys), 1),
            *(InputInContext(key, "t1", 1) for key in keys),
            _error_turn("t1", api_error_status=429, errors=("rate_limit",)),
        ]

    rt = harness_runtime(ConcurrentRejectEngine(script=script), agent_id=agent_id)
    with pytest.raises(HarnessTurnHaltedError):
        await harness_turn_node(AgentState(), rt, config(agent_id))

    assert row_status(db_conn, chat_id) == "pending"
    assert _halt(db_conn, agent_id) == (
        2,
        HALT_REASON_QUOTA_EXHAUSTED,
        SUPPRESS_REASON_PERMANENT_REJECT,
    )


# meiva:note
# an earlier Task, 2026-11-19: rows a quota abort returned to the queue were handed to the resumed Claude
# Code CLI under the key they first had, so under a uuid the CLI already held. The CLI echoes such a
# message and then drops it: no turn, no result. The foreground waited for the turn forever, the
# agent showed as running, and everything queued behind it was stuck. `DedupingEngine` answers the
# way that CLI does: an input under a key it has not recorded starts a turn (the first one runs out
# of quota when `quota_first`); an input under a key it recorded is echoed and nothing follows.
class DedupingEngine(FakeEngine):
    def __init__(self, *, quota_first: bool = False) -> None:
        super().__init__(script=self._answer)
        self.recorded: set[str] = set()
        self._quota_first = quota_first
        self._turns = 0

    def _answer(self, inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        keys = [item.key for item in inputs]
        self._turns += 1
        turn_id = f"t{self._turns}"
        echo = [
            TurnStarted(turn_id, TurnOrigin.INPUT, tuple(keys), 1),
            *(InputInContext(key, turn_id, 1) for key in keys),
        ]
        if any(key in self.recorded for key in keys):
            return echo
        self.recorded.update(keys)
        if self._quota_first and self._turns == 1:
            limit = "You've hit your weekly limit · resets Nov 23 at 2pm (UTC)"
            quota = _error_turn(
                turn_id, api_error_status=429, error_code="rate_limit", errors=(limit,)
            )
            return [*echo, quota]
        return in_a_turn(keys, "MEIVA_HIDE_FROM_USER\ndone", turn_id=turn_id)


def _with_stall_seconds(rt: Runtime[MeivaContext], seconds: float) -> Runtime[MeivaContext]:
    agent = AgentSlices.resolve({"harness_turn_stall_seconds": seconds}, default_reader=defaults())
    return replace(rt, context=replace(rt.context, agent=agent))


# meiva:note
# The incident at the foreground: the input enters the context, the quota runs out, the row goes back
# to the queue; the next run (a resurrect, a new message, or the ordinary delivery loop taking the row
# again) hands it over under a key the CLI has not recorded, so the CLI runs a turn. Under the old key
# the second run stalls instead.
async def test_a_handed_back_row_is_handed_over_under_a_new_key_and_starts_a_turn(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "check the release")
    engine = DedupingEngine(quota_first=True)
    rt = _with_stall_seconds(harness_runtime(engine, agent_id=agent_id), 5.0)

    with pytest.raises(HarnessTurnHaltedError) as halted:
        await harness_turn_node(AgentState(), rt, config(agent_id))
    assert halted.value.reason == HALT_REASON_QUOTA_EXHAUSTED
    _assert_requeued_pending(db_conn, (chat_id,), expected_retries=1)
    payload, _claimed_at = _row_meta(db_conn, chat_id)
    assert payload is not None and payload[HANDED_KEYS_FIELD] == [input_key(chat_id)]

    later = insert_row(db_conn, agent_id, "chat", "user", "the quota is reset, go on")
    _ = await harness_turn_node(AgentState(), rt, config(agent_id))

    first, second = engine.delivered
    assert [item.key for item in first] == [input_key(chat_id)]
    assert [item.key for item in second] == [f"{input_key(chat_id)}-handback-1"]
    assert [row_status(db_conn, i) for i in (chat_id, later)] == ["done", "done"]


# meiva:note
# Whatever leaves a turn with nothing more to say (here the same dropped input), no event within
# `harness_turn_stall_seconds` ends it: the session is retired, the inputs go back to the queue
# counted, the agent halts with `turn_stalled`, and the warning names it.
async def test_a_turn_with_no_event_past_the_threshold_halts_and_hands_its_inputs_back(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    agent_id = agent_row(db_conn)
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "are you there")
    engine = DedupingEngine()
    engine.recorded.add(input_key(chat_id))
    rt = _with_stall_seconds(harness_runtime(engine, agent_id=agent_id), 0.5)

    async with asyncio.timeout(10):
        with pytest.raises(HarnessTurnHaltedError) as halted:
            await harness_turn_node(AgentState(), rt, config(agent_id))

    assert halted.value.reason == HALT_REASON_TURN_STALLED
    assert halted.value.requeued_inbound_ids == (chat_id,)
    assert "turn stalled" in engine.retired
    _assert_requeued_pending(db_conn, (chat_id,), expected_retries=1)
    assert _halt(db_conn, agent_id) == (1, HALT_REASON_TURN_STALLED, None)
    (warning,) = loguru_records.extras(event="harness_turn_stalled", level="WARNING")
    assert warning["requeued_count"] == 1
    assert warning["stall_seconds"] == 0.5


# meiva:note
# The threshold bounds silence, not the turn: a turn that keeps streaming runs past it and completes.
async def test_a_turn_that_keeps_sending_events_outlives_the_threshold(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "think for a while")

    class SlowEngine(FakeEngine):
        streaming: asyncio.Task[None] | None = None

        async def deliver(
            self, inputs: Sequence[HarnessInput], *, compaction_note: str = ""
        ) -> None:
            self.delivered.append(list(inputs))
            keys = tuple(item.key for item in inputs)

            async def stream() -> None:
                self.emit(
                    TurnStarted("t1", TurnOrigin.INPUT, keys, 1),
                    *(InputInContext(key, "t1", 1) for key in keys),
                )
                for _ in range(6):
                    await asyncio.sleep(0.2)
                    self.emit(TextDelta("t1", "."))
                self.emit(completed("t1", "MEIVA_HIDE_FROM_USER\ndone"))

            self.streaming = asyncio.get_running_loop().create_task(stream())

    engine = SlowEngine()
    rt = _with_stall_seconds(harness_runtime(engine, agent_id=agent_id), 0.5)

    async with asyncio.timeout(10):
        _ = await harness_turn_node(AgentState(), rt, config(agent_id))

    assert row_status(db_conn, chat_id) == "done"
    assert engine.retired == []


async def _start_virtual_turn(
    db: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    engine: FakeEngine,
    *,
    agent_id: int | None = None,
    prompt: str = "start job",
    wait_done: bool = True,
) -> tuple[int, int, ProbeTimers, asyncio.Task[object]]:
    aid = agent_row(db) if agent_id is None else agent_id
    chat_id = insert_row(db, aid, "chat", "user", prompt)
    timers = ProbeTimers(start=100.0)
    rt = with_virtual_clock(harness_runtime(engine, agent_id=aid), timers)
    task: asyncio.Task[object] = asyncio.create_task(
        harness_turn_node(AgentState(), rt, config(aid))
    )
    await engine.wait_deliveries(1)
    if wait_done:
        await wait_until(lambda: row_status(db, chat_id) == "done", "initial input committed")
    return aid, chat_id, timers, task


# meiva:note
async def test_answered_background_turn_outlives_stall_threshold_without_recognized_work(
    db_conn: psycopg.Connection, harness_runtime: RuntimeFixture, loguru_records: LogRecords
) -> None:
    agent_id = agent_row(db_conn)
    db_conn.execute(
        "UPDATE agents_meta SET last_turn_fatal_at = now() - interval '20 minutes', "
        "last_turn_fatal_reason = 'prior error' WHERE id = %s",
        (agent_id,),
    )
    db_conn.commit()
    engine = FakeEngine(
        script=lambda inputs: turn_events(
            inputs,
            ToolUse("t1", "t1#1", "run_workflow", {"Name": "training"}),
            ToolResult("t1", "t1#1", False, "running in background"),
            AssistantText("t1", "MEIVA_DISPLAY_TO_USER\nStarted background training."),
        )
    )
    engine.parent_idle = True
    async with asyncio.timeout(10):
        _, _, timers, task = await _start_virtual_turn(
            db_conn, harness_runtime, engine, agent_id=agent_id
        )
        await timers.advance_and_probe(engine, 10_000.0)
        assert not task.done() and engine.retired == []
        engine.emit(completed("t1", "MEIVA_DISPLAY_TO_USER\nBackground training finished."))
        await task
    assert engine.retired == [] and _halt(db_conn, agent_id) == (0, None, None)
    assert not loguru_records.extras(event="harness_turn_stalled")
    assert not loguru_records.extras(event="llm_turn_aborted")
    db_conn.commit()
    row = db_conn.execute(
        "SELECT last_message_text, last_turn_fatal_at, last_turn_fatal_reason "
        "FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone()
    assert row == ("Background training finished.", None, None)


@pytest.mark.parametrize(
    "acknowledged", [False, True], ids=["unacked_handed", "in_context_no_reply"]
)
async def test_unanswered_input_stalls_at_900s_virtual_clock_and_requeues(
    acknowledged: bool,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    engine = FakeEngine(script=turn_events if acknowledged else (lambda _i: []))
    agent_id = agent_row(db_conn)
    async with asyncio.timeout(10):
        _, chat_id, timers, task = await _start_virtual_turn(
            db_conn, harness_runtime, engine, agent_id=agent_id, wait_done=acknowledged
        )
        engine.records = {input_key(chat_id): Reconciliation.NOT_FOUND}
        await timers.advance_and_probe(engine, 899.0)
        assert not task.done()
        timers.advance(1.0)
        engine.notify_inbound()
        with pytest.raises(HarnessTurnHaltedError) as halted:
            await task
    assert (
        halted.value.reason == HALT_REASON_TURN_STALLED
        and halted.value.requeued_inbound_ids == (chat_id,)
    )
    _assert_requeued_pending(db_conn, (chat_id,), expected_retries=1)
    assert "turn stalled" in engine.retired and _halt(db_conn, agent_id) == (
        1,
        HALT_REASON_TURN_STALLED,
        None,
    )
    (warning,) = loguru_records.extras(event="harness_turn_stalled", level="WARNING")
    assert warning["requeued_count"] == 1 and warning["stall_seconds"] == 900.0


@pytest.mark.parametrize(
    ("tail_events", "expected_reason", "expected_event"),
    [
        (
            (_error_turn("t1", api_error_status=429, errors=("Individual quota reached.",)),),
            HALT_REASON_QUOTA_EXHAUSTED,
            "harness_quota_exhausted",
        ),
        ((), HALT_REASON_TURN_STALLED, "harness_turn_stalled"),
    ],
)
async def test_post_tool_quota_or_stall_without_reply_trips_breaker_without_requeue(
    tail_events: tuple[BridgeEvent, ...],
    expected_reason: str,
    expected_event: str,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    engine = FakeEngine(
        script=lambda inputs: turn_events(
            inputs,
            ToolUse("t1", "t1#1", "run_command", {"CommandLine": "echo ok"}),
            ToolResult("t1", "t1#1", False, "ok"),
            *tail_events,
        )
    )
    async with asyncio.timeout(10):
        agent_id, chat_id, timers, task = await _start_virtual_turn(
            db_conn, harness_runtime, engine, wait_done=not tail_events
        )
        if not tail_events:
            timers.advance(900.0)
            engine.notify_inbound()
        with pytest.raises(HarnessTurnHaltedError) as halted:
            await task
    assert halted.value.reason == expected_reason and halted.value.requeued_inbound_ids == ()
    assert row_status(db_conn, chat_id) == "done" and _halt(db_conn, agent_id) == (
        1,
        expected_reason,
        None,
    )
    (warning,) = loguru_records.extras(event=expected_event, level="WARNING")
    assert warning["requeued_count"] == 0


# meiva:note
# Harness-agnostic silence floor protects pre-reply schedule timers; unreported schedules still stall.
async def test_engine_silence_floor_outlives_stall_threshold_while_unreported_schedule_stalls(
    db_conn: psycopg.Connection, harness_runtime: RuntimeFixture
) -> None:
    def schedule_script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        return turn_events(
            inputs,
            ToolUse("t1", "t1#1", "schedule", {"DurationSeconds": 1800, "Prompt": "check"}),
            ToolResult("t1", "t1#1", False, "task id: conv-1/task-1"),
        )

    engine = FakeEngine(script=schedule_script)
    engine.silence_floor = lambda turns: 1900.0 if turns == frozenset({"t1"}) else None
    async with asyncio.timeout(10):
        _, chat_id, timers, task = await _start_virtual_turn(db_conn, harness_runtime, engine)
        await timers.advance_and_probe(engine, 1800.0)
        assert not task.done()
        engine.emit(completed("t1", "MEIVA_DISPLAY_TO_USER\ntimer fired"))
        await task
    assert row_status(db_conn, chat_id) == "done" and engine.retired == []

    mcp_engine = FakeEngine(script=schedule_script)
    async with asyncio.timeout(10):
        _, _, timers2, task2 = await _start_virtual_turn(db_conn, harness_runtime, mcp_engine)
        timers2.advance(900.0)
        mcp_engine.notify_inbound()
        with pytest.raises(HarnessTurnHaltedError) as halted:
            await task2
    assert halted.value.reason == HALT_REASON_TURN_STALLED and "turn stalled" in mcp_engine.retired
