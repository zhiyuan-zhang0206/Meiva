from langchain_core.messages import HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.values import NoteTag
from meiva_harness.history.timeline import build_timeline_items
from meiva_harness.messages.kwargs import MeivaMsgType


def test_historical_termination_notice_keeps_its_timeline_timestamp() -> None:
    items, _ = build_timeline_items(
        [
            HumanMessage(
                content="Agent #101 (worker) terminated (by self).\n\nMessage:\nDone",
                additional_kwargs={
                    "meiva_msg_type": MeivaMsgType.SYSTEM_NOTE.value,
                    "meiva_note_tag": NoteTag.AGENT_TERMINATED.value,
                    "meiva_created_at": "2026-01-01T00:00:00+00:00",
                },
            )
        ],
        inputs=TimestampPolicy.off(),
    )
    assert len(items) == 1
    assert items[0].kind == "system_note"
    assert items[0].source == NoteTag.AGENT_TERMINATED.value
    assert items[0].show_timestamp is True
