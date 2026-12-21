"""Verify how the Meta Harness projects harness wake polarity."""

from base.lm.harness import HarnessCause
from base.lm.harness.session.transcript.entries import AgentText, Notice, Order
from meiva_meta_harness.agent_host.history.transcript_timeline.items import ReplyPolicy
from meiva_meta_harness.agent_host.history.transcript_timeline.project import RecordProjector
from meiva_meta_harness.domain.timeline.visibility import evaluate_item_visibility


def test_record_projector_propagates_non_human_wake() -> None:
    projector = RecordProjector(
        policy=ReplyPolicy(explicit_visibility=False, delivery_mode=None),
        render_tool=lambda name, _inp: name,
        wire_id=str,
    )
    projected = projector.feed(
        [
            Notice(
                key="n1",
                order=Order(1),
                turn="t1",
                text="timer",
                cause=HarnessCause.SCHEDULED_WAKE,
            ),
            AgentText(key="m1", order=Order(2), turn="t1", text="Checking worker..."),
            AgentText(
                key="m2",
                order=Order(3),
                turn="t1",
                text="Meiva agent to user: All green.",
            ),
        ],
        tail=True,
        release_held=False,
    )

    assert [
        (
            p.item.payload,
            evaluate_item_visibility(p.item).display_text,
            evaluate_item_visibility(p.item).user_facing,
        )
        for p in projected.items
        if p.item.kind == "assistant_message"
    ] == [
        ("Checking worker...", "Checking worker...", False),
        ("Meiva agent to user: All green.", "All green.", True),
    ]
