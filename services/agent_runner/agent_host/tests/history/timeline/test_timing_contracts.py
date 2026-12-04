from datetime import UTC, datetime, timedelta
from uuid import uuid4

from base.agents.history.timeline_item import TimelineItem
from base.agents.runtime_events.timing import (
    BlockIdentity,
    BlockObservation,
    ObservationLedger,
    TurnTiming,
)
from base.api_contracts.runtime_event import format_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.events.live.projection import ReasoningStart, TimelineDraft
from services.agent_runner.agent_host.runtime_timeline import TimelineScope, publication_intent
from services.agent_runner.agent_host.timeline.live_tracker import LiveBlockTracker


def test_turn_timing_preserves_milliseconds_and_clamps_regressing_observations() -> None:
    opened_at = datetime(2026, 12, 4, 5, 0, 0, 125000, tzinfo=UTC)
    older = opened_at - timedelta(seconds=2)
    later = opened_at + timedelta(milliseconds=341)
    clock = TurnTiming(opened_at, cursor=older)
    assert clock.complete("reasoning", later) == (opened_at, later)
    assert clock.instant(older) == (later, later)
    assert clock.finish("reply", opened_at, older) == later
    future_start = later + timedelta(milliseconds=142)
    assert clock.finish("reply", future_start, older) == future_start


def test_tool_results_keep_their_call_end_with_parallel_tools() -> None:
    opened_at = datetime(2026, 12, 4, 5, 0, 0, 125000, tzinfo=UTC)
    first = opened_at + timedelta(milliseconds=103)
    second = opened_at + timedelta(milliseconds=346)
    reply = opened_at + timedelta(milliseconds=705)
    clock = TurnTiming(opened_at)
    assert clock.complete("tool_call", first, call_key="alpha") == (opened_at, first)
    assert clock.complete("tool_call", second, call_key="beta") == (first, second)
    assert clock.complete("reply", reply) == (second, reply)
    assert clock.start_for("tool_result", call_key="alpha") == first
    assert clock.start_for("tool_result", call_key="beta") == second
    assert clock.start_for("tool_result", call_key="unknown") == second


def test_tool_result_starts_at_its_call_end_after_clock_advances() -> None:
    opened = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    call_end = opened + timedelta(milliseconds=341)
    result_arrived = call_end + timedelta(seconds=6)
    blocks = LiveBlockTracker(
        agent_id=1, epoch=0, context_id="context", turn_id="turn", turn_started_at=opened
    )
    emitted: list[str] = []
    assert blocks.emit(
        "call",
        "tool_call",
        "inspect",
        replace=False,
        done=True,
        now=call_end,
        enqueue=emitted.append,
    )
    assert blocks.emit(
        "output",
        "tool_result",
        "done",
        replace=False,
        done=True,
        now=result_arrived,
        call_key="call",
        enqueue=emitted.append,
    )
    output = TimelineDraft.model_validate_json(emitted[-1])
    assert (output.started_at, output.ended_at) == (
        format_utc_ms(call_end),
        format_utc_ms(result_arrived),
    )


def test_unkeyed_drafts_leave_capacity_for_delayed_durable_observations() -> None:
    opened = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    ledger = ObservationLedger(1)
    ledger.open_turn("turn", agent_id=1, harness="codex")
    blocks = LiveBlockTracker(
        agent_id=1,
        epoch=0,
        context_id="context",
        turn_id="turn",
        turn_started_at=opened,
        observations=ledger,
    )
    emitted: list[str] = []
    stable = BlockIdentity("turn", "tool_result", "keyed-output")
    assert blocks.emit(
        stable.block_id,
        "tool_result",
        "work",
        replace=False,
        done=True,
        now=opened,
        enqueue=emitted.append,
    )
    for _ in range(5):
        assert blocks.emit(
            blocks.next_unkeyed_id("live"),
            "reply",
            "unkeyed",
            replace=True,
            done=True,
            now=opened,
            enqueue=emitted.append,
        )
    ledger.end_turn("turn")
    assert ledger.get(stable) is not None
    ledger.acknowledge((stable,))
    outcome = ledger.take_coverage("turn")
    assert outcome.reported
    assert (outcome.observed, outcome.matched, outcome.file_derived, outcome.unmatched) == (
        1,
        1,
        5,
        0,
    )


def test_native_message_position_has_a_new_identity_after_compaction() -> None:
    from uuid import uuid4

    from base.api_contracts.user_delivery import UserDeliveryMode
    from base.clock.tests.fakes import clock_at
    from base.native_process.runtime_incarnation import RuntimeWriteLease
    from base.native_process.turn_identity import HostedTurnResources, NativeTurn
    from services.agent_runner.agent_host.runtime_timeline import TimelineScope
    from services.agent_runner.agent_host.timeline.drafts import NativeDrafts

    opened = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    lease = RuntimeWriteLease(uuid4(), "machine", "meiva", 0, None, 1)

    async def no_stop(_verb: object) -> None:
        return None

    native = NativeTurn(1, lease.id, 1, no_stop, started_at=opened)
    ledger = ObservationLedger(16)
    observer = NativeDrafts(
        TimelineScope(0, uuid4(), UserDeliveryMode.NAIVE.value, reference_ready=True),
        lease,
        HostedTurnResources(native_turn=native),
        clock=clock_at(opened),
        observations=ledger,
    )
    frames: list[str] = []
    observer(ReasoningStart(agent_id=1, item_id="1.0").model_dump_json(), frames.append)
    native.context_version = 1
    observer(ReasoningStart(agent_id=1, item_id="1.0").model_dump_json(), frames.append)
    _ = observer.close_open_blocks(frames.append)
    snapshot = observer.snapshot()
    assert snapshot is not None
    assert len(snapshot.blocks) == len({block.block_id for block in snapshot.blocks}) == 2
    for block in snapshot.blocks:
        assert block.block_id is not None
        assert ledger.get(BlockIdentity(snapshot.turn_id, "reasoning", block.block_id)) is not None


def test_native_block_without_an_observation_or_message_time_is_untimed() -> None:
    from uuid import uuid4

    from langchain_core.messages import AIMessage

    from base.api_contracts.user_delivery import UserDeliveryMode
    from services.agent_runner.agent_host.runtime_timeline import TimelineScope
    from services.agent_runner.agent_host.timeline.native import project_native_messages

    context = uuid4()
    events, _ = project_native_messages(
        1,
        0,
        context,
        uuid4(),
        "checkpoint",
        [AIMessage(content="Reply")],
        0,
        TimelineScope(0, context, UserDeliveryMode.NAIVE.value, reference_ready=True),
        timing=TurnTiming(datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)),
    )
    assert len(events) == 1
    assert (events[0].started_at, events[0].ended_at) == (None, None)


def test_on_admission_activation_publishes_only_replies_from_the_new_stream() -> None:
    cutoff = datetime(2026, 12, 4, 11, tzinfo=UTC)
    scope = TimelineScope(0, uuid4(), UserDeliveryMode.PREFIX.value, True, cutoff)
    key = "A" * 43
    historical = TimelineItem(
        item_id="1.0",
        kind="agent_chat",
        payload="previous reply",
        created_at=format_utc_ms(cutoff - timedelta(seconds=1)),
    )
    assert publication_intent(historical, key, "previous", scope) is None
    unknown = historical.model_copy(update={"created_at": None})
    assert publication_intent(unknown, key, "unknown", scope) is None
    observation = BlockObservation(started_at=cutoff, ended_at=cutoff)
    live = publication_intent(unknown, key, "new", scope, observation=observation)
    assert live is not None and live.business_key == "new"
