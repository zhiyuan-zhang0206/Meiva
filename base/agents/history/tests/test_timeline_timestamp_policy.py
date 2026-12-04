from datetime import UTC, datetime

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from base.agents.history.runtime_locators import BodyIdentity, source_key
from base.agents.history.timeline import build_timeline_items, timeline_default_limit
from base.agents.history.timeline_item import ResolvedTimelineBody
from base.agents.messages.kwargs import MeivaMsgType, NoteTag
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.runtime_event import RuntimeBodyState
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig

_INSTANT = datetime(2026, 10, 4, 12, tzinfo=UTC)
_CLOCK = Clock(ClockConfig("UTC", "UTC", False), now=lambda: _INSTANT, timers=SYSTEM_TIMERS)


def test_each_renderer_follows_its_own_policy() -> None:
    message = HumanMessage(
        content="summary", additional_kwargs={"meiva_msg_type": "compact_summary"}
    )
    stamped = TimestampPolicy.from_clock(_CLOCK, timestamps_enabled=True)
    bare = TimestampPolicy.from_clock(_CLOCK, timestamps_enabled=False)

    rendered, _ = build_timeline_items([message], inputs=stamped)
    assert rendered[0].payload == "Compact summary [2026-10-04 12:00:00]:\n\nsummary"
    rendered, _ = build_timeline_items([message], inputs=bare)
    assert rendered[0].payload == "Compact summary:\n\nsummary"


def test_plain_messages_carry_no_timestamp_and_limit_is_live() -> None:
    items, count = build_timeline_items(
        [HumanMessage(content="plain")],
        inputs=TimestampPolicy.from_clock(_CLOCK, timestamps_enabled=True),
    )
    assert count == 1 and items[0].payload == "plain"
    limit = 7
    assert timeline_default_limit(limit_reader=lambda: limit) == 7
    limit = 11
    assert timeline_default_limit(limit_reader=lambda: limit) == 11


def test_historical_termination_notice_keeps_its_timeline_timestamp() -> None:
    items, _ = build_timeline_items(
        [
            HumanMessage(
                content="Agent #8528 (worker) terminated (by self).\n\nMessage:\nDone",
                additional_kwargs={
                    "meiva_msg_type": MeivaMsgType.SYSTEM_NOTE.value,
                    "meiva_note_tag": NoteTag.AGENT_TERMINATED.value,
                    "meiva_created_at": "2026-11-22T15:00:00+00:00",
                },
            )
        ],
        inputs=TimestampPolicy.off(),
    )
    assert len(items) == 1
    assert items[0].kind == "system_marker"
    assert items[0].source == NoteTag.AGENT_TERMINATED.value
    assert items[0].show_timestamp is True


def test_body_resolution_preserves_checkpoint_duration_observations() -> None:
    items, _ = build_timeline_items(
        [
            AIMessage(
                content=[{"type": "thinking", "thinking": "Decide what to run"}],
                additional_kwargs={"meiva_reasoning_ms_by_block": {"0": 720}},
            ),
            ToolMessage(
                content="finished",
                tool_call_id="call-1",
                additional_kwargs={
                    "meiva_msg_type": MeivaMsgType.EXEC_OUTPUT.value,
                    "meiva_exec_ms": 450,
                },
            ),
        ],
        inputs=TimestampPolicy.off(),
    )
    locators = tuple(
        BodyIdentity(seq=str(index), source_key=source_key(1, "native", item.item_id, "body"))
        for index, item in enumerate(items, start=1)
    )
    bodies = ResolvedTimelineBody.for_locators(
        locators,
        RuntimeBodyState.NO_BODY,
        dict(zip((loc.seq for loc in locators), items, strict=True)),
    )
    assert [body.measured_duration_ms for body in bodies] == [720, 450]
    assert all("measured_duration_ms" not in item.model_dump() for item in items)
