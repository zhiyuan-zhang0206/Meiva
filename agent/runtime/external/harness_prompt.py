from collections.abc import Sequence
from dataclasses import replace

from agent.db import ClaimedInbound
from agent.preparation.external import TurnFacts, prepare_external
from agent.preparation.inbound import is_human_wake_item, prepare_external_inbound
from agent.preparation.prepare import HOOK_NOTES_KEY
from agent.preparation.prompt.compaction import ONGOING_COMPACT_REMINDER
from agent.preparation.prompt.context_notes import ongoing_context
from agent.preparation.question_context import read_agent_open_questions
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import external_preparation_key, external_wire_input_key
from base.agents.messages.inbound import InboundKind
from base.agents.questions.render import reinjection_text
from base.lm.harness import HarnessInput, ImageBlock, TextBlock

from .harness_foreground import Handed, WakePlan, plan_wake
from .harness_inbox import is_passive
from .harness_render import native_images, render_messages, skipped_images_note


def render_wake(
    ctx: MeivaContext,
    rows: Sequence[ClaimedInbound],
    synthetic: Sequence[tuple[Handed, str]],
    *,
    direct: bool = False,
) -> WakePlan:
    parts: list[tuple[Handed, str, bool]] = []
    images: dict[str, tuple[ImageBlock, ...]] = {}
    inline: dict[str, str] = {}
    for row in rows:
        entry = Handed.from_claim(row, human=is_human_wake_item(row))
        if direct:
            if not entry.attempts:
                raise ValueError("hosted outbound input has no claim time")
            entry = replace(entry, key=external_wire_input_key(row.id, row.payload))
        messages = prepare_external_inbound(ctx, row)
        text = render_messages(messages)
        blocks, skipped = native_images(messages)
        if skipped:
            text = f"{text}\n\n{skipped_images_note(skipped)}"
        elif blocks:
            inline[entry.key] = render_messages(messages, inline_images=True)
        images[entry.key] = blocks
        parts.append((entry, text, is_passive(row)))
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


async def prepare_prompt(
    ctx: MeivaContext,
    agent_id: int,
    rows: Sequence[ClaimedInbound],
    first: HarnessInput,
    *,
    compacted: bool,
) -> HarnessInput:
    chats = [row for row in reversed(rows) if row.kind == InboundKind.CHAT]
    newest = tuple(row.content for row in chats)
    note = await prepare_external(
        ctx,
        agent_id,
        attempt_id=external_preparation_key(first.key),
        turn=TurnFacts(
            newest_text=newest,
            recallable=bool(newest),
            direct_skill_inbound=any(
                row.source == "user" or row.source.startswith("schedule:") for row in chats
            ),
            peer_message=next(
                (row.content for row in chats if row.source.startswith("agent:")), None
            ),
            compacted=compacted,
        ),
    )
    return replace(first, blocks=(*first.blocks, TextBlock(note))) if note else first
