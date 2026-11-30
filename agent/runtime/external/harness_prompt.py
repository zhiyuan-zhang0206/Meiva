from collections.abc import Sequence

from agent.db import ClaimedInbound
from agent.preparation.inbound import is_human_wake_item, prepare_external_inbound
from agent.preparation.prepare import HOOK_NOTES_KEY
from agent.preparation.prompt.compaction import ONGOING_COMPACT_REMINDER
from agent.preparation.prompt.context_notes import ongoing_context
from agent.preparation.question_context import read_agent_open_questions
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import row_input_key
from base.agents.questions.render import reinjection_text
from base.lm.harness import ImageBlock

from .harness_foreground import Handed, WakePlan, plan_wake
from .harness_inbox import is_passive
from .harness_render import native_images, render_messages, skipped_images_note


def render_wake(
    ctx: MeivaContext,
    rows: Sequence[ClaimedInbound],
    synthetic: Sequence[tuple[Handed, str]],
) -> WakePlan:
    parts: list[tuple[Handed, str, bool]] = []
    images: dict[str, tuple[ImageBlock, ...]] = {}
    inline: dict[str, str] = {}
    for row in rows:
        key = row_input_key(row.id, row.payload)
        messages = prepare_external_inbound(ctx, row)
        text = render_messages(messages)
        blocks, skipped = native_images(messages)
        if skipped:
            text = f"{text}\n\n{skipped_images_note(skipped)}"
        elif blocks:
            inline[key] = render_messages(messages, inline_images=True)
        images[key] = blocks
        parts.append((Handed(key, row.id, human=is_human_wake_item(row)), text, is_passive(row)))
    return plan_wake(
        synthetic, parts, images, inline_image_text=inline, hook_notes_key=HOOK_NOTES_KEY
    )


# meiva:link base/lm/harness/docs/harness.md
async def compaction_note(ctx: MeivaContext, agent_id: int) -> str:
    questions = reinjection_text(
        await read_agent_open_questions(ctx, agent_id),
        source="read from the database, not from your summary",
    )
    ongoing = ongoing_context(ctx, agent_id)
    return "\n\n".join(
        filter(None, (questions, ongoing, ONGOING_COMPACT_REMINDER if ongoing else ""))
    )
