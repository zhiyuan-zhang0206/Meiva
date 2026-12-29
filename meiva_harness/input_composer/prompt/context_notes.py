# meiva:note
# What Meiva Harness itself tells a new context window: facts about its own execution that MMHR cannot
# know. Everything else an Agent is told at the start of a window comes from MMHR with the input.
# meiva:link meiva_harness/agent/graph/docs/context-notes/context-notes.md
from __future__ import annotations

from collections.abc import Callable, Sequence
from uuid import UUID

from langchain_core.messages import HumanMessage

from base.agents.prompt.note_text import (
    exec_timeout_text,
)
from base.agents.prompt.profile import INPUT_PROFILES
from base.agents.prompt.sdk_scope import ExpandSkip, SkippedExpand
from base.api_contracts.harness.values import NoteTag
from base.log import logger
from meiva.support.context import MeivaContext
from meiva_harness.input_composer.message import harness_note_message

from .live import (
    effective_sdk_disable,
    skipped_expand_entries,
)


def _established_agent_id(ctx: MeivaContext, note: str) -> UUID | None:

    from meiva.sdk_surface.context.process.agent_identity import agent_id

    aid = agent_id(ctx)
    if aid is None:
        logger.debug("[context-notes] {} note skipped: no agent identity established", note)
    return aid


def exec_timeout_note(ctx: MeivaContext) -> HumanMessage | None:

    if not INPUT_PROFILES[ctx.harness].codeact_timeout:
        return None
    if _established_agent_id(ctx, "exec-timeout") is None:
        return None
    now = ctx.require_clock().now()
    return harness_note_message(
        content=exec_timeout_text(ctx.require_agent().sandbox.exec_timeout_seconds),
        tag=NoteTag.EXEC_TIMEOUT,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )


# meiva:note
# What the agent reads when its own expand configuration named entries this window's SDK reference
# could not carry: the entries by name and why, then the two ways out (open it now, or fix the
# entry). A generic "some entries were skipped" would leave the agent unable to correct anything,
# which is the gap these clauses close. The clauses are here rather than in `note_text.py` for the same
# reason the skill framings are: the note composes them with facts it already holds.
_SDK_EXPAND_SKIP_CLAUSE = {
    ExpandSkip.MISSING_MEMBER: "no member of that namespace has this name (a typo?)",
    ExpandSkip.NOT_A_TARGET: "not a member meiva.help documents (a live object or a plain value)",
}

_SDK_EXPAND_FRAMING = (
    "Your SDK reference above is missing {count} {noun} your configuration asked to expand:\n\n"
    "{listed}\n\n"
    "The rest of the reference is complete. Call meiva.help(...) on what you wanted in this turn, "
    "or correct the sdk_expand_in_system_prompt entry (the agent setting behind MEIVA_SDK_EXPAND) "
    "so the next window carries it."
)


def sdk_expand_skipped_text(entries: Sequence[SkippedExpand]) -> str:
    listed = "\n".join(
        f"- meiva.{entry.path}: {_SDK_EXPAND_SKIP_CLAUSE[entry.kind]}" for entry in entries
    )
    noun = "entry" if len(entries) == 1 else "entries"
    return _SDK_EXPAND_FRAMING.format(count=len(entries), noun=noun, listed=listed)


# meiva:note
# The note itself: it rides the head like every framework note, so a second turn does not repeat it,
# and a compaction establishes a new window and states it again — that window's problem, not noise.
def sdk_expand_note(ctx: MeivaContext) -> HumanMessage | None:
    slices = ctx.require_agent()
    skipped = skipped_expand_entries(
        slices.read("agent", "sdk_expand_in_system_prompt"),
        disabled=effective_sdk_disable(slices.prompt.sdk_disable),
    )
    if not skipped:
        return None
    now = ctx.require_clock().now()
    return harness_note_message(
        content=sdk_expand_skipped_text(skipped),
        tag=NoteTag.SDK_EXPAND,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )


# meiva:note
# In reading order. Whether a note shows a timestamp in the timeline is declared by its tag
# (`_NO_TIMESTAMP_NOTE_TAGS` in `meiva_harness/history/timeline.py`).
FRAMEWORK_NOTES: tuple[Callable[[MeivaContext], HumanMessage | None], ...] = (
    exec_timeout_note,
    sdk_expand_note,
)


def context_notes(ctx: MeivaContext) -> list[HumanMessage]:
    return [note for build in FRAMEWORK_NOTES if (note := build(ctx)) is not None]
