from __future__ import annotations

from langchain_core.messages import AnyMessage
from pydantic import BaseModel, Field

from base.api_contracts.memory_search import MEMORY_CONTEXT_MAX_BLOCKS
from meiva_harness.context.external_attachment.nodes import CLAIM, NodeName


# meiva:note
# Compaction bookkeeping nested under `BaseAgentState.compact`. `version` increments
# monotonically on each compaction and never resets; `understanding_cut_index` and
# `understanding_cut_tokens` reset to 0 with each segment via `next_segment`.
# Last-value channel: writers `model_copy(update=...)` only the fields they change.
# meiva:link meiva_harness/agent/docs/state.md
class CompactState(BaseModel):
    version: int = 0
    reminder_shown: bool = False
    reminder_seen_version: int = 0
    understanding_cut_index: int = 0
    understanding_cut_tokens: int = 0

    def next_segment(self) -> CompactState:
        return self.model_copy(
            update={
                "version": self.version + 1,
                "understanding_cut_index": 0,
                "understanding_cut_tokens": 0,
            }
        )


# meiva:link meiva_harness/agent/docs/state.md
class AttachEntry(BaseModel):
    path: str
    label: str | None


def _new_pending_attachments() -> list[AttachEntry]:
    return []


# meiva:note
# Files registered during a turn, drained into a media message by the exec node at
# the end of the registering turn (with claim-boundary drain as fallback).
# meiva:link meiva_harness/agent/docs/state.md
class AttachState(BaseModel):
    pending: list[AttachEntry] = Field(default_factory=_new_pending_attachments)


# meiva:note
# Passive-recall bookkeeping nested under `BaseAgentState.memory`. `injected_paths`
# accumulates surfaced note paths within one compaction `window` so notes are not
# re-injected in the same context window. `injected_blocks` retains the latest
# bounded `path -> snippet` entries (never `MEMORY.md` / `index.md`) so Stage-2
# `gemini-decision-2` reranking avoids semantically redundant recall within the
# same context window. Both reset when `window` advances on compaction.
# meiva:link meiva_harness/agent/docs/state.md
class MemoryState(BaseModel):
    injected_paths: set[str] = Field(default_factory=set)
    injected_blocks: dict[str, str] = Field(default_factory=dict)
    window: int = 0


# meiva:note
# Unions `injected_paths` and accumulates bounded `injected_blocks` within one
# compaction window; replaces the whole record when `new.window > old.window`.
# meiva:link meiva_harness/agent/docs/state.md
def memory_state_merge(old: MemoryState, new: MemoryState) -> MemoryState:
    if new.window > old.window:
        return MemoryState(
            injected_paths=set(new.injected_paths),
            injected_blocks=dict(list(new.injected_blocks.items())[-MEMORY_CONTEXT_MAX_BLOCKS:]),
            window=new.window,
        )
    merged_blocks = dict(old.injected_blocks)
    for path, snippet in new.injected_blocks.items():
        merged_blocks.setdefault(path, snippet)
    if len(merged_blocks) > MEMORY_CONTEXT_MAX_BLOCKS:
        merged_blocks = dict(list(merged_blocks.items())[-MEMORY_CONTEXT_MAX_BLOCKS:])
    return MemoryState(
        injected_paths=old.injected_paths | new.injected_paths,
        injected_blocks=merged_blocks,
        window=old.window,
    )


# meiva:note
# Skill display identifiers listed in the standing `# Capabilities` SystemMessage.
# `None` on pre-existing checkpoints causes the drift check to adopt the live
# catalog as baseline without announcing the entire catalog as newly installed.
# meiva:link meiva_harness/agent/graph/docs/system-prompt/capability-index-freshness.md
class CapabilitiesState(BaseModel):
    indexed: set[str] | None = None


# meiva:note
# Skill identifiers offered by recall notes in the current `compact.version` window;
# cleared alongside `BaseAgentState.skill_reads` when `window` advances.
# meiva:link meiva_harness/agent/graph/docs/skill-recall.md
class SkillRecallState(BaseModel):
    prompted: set[str] = Field(default_factory=set)
    window: int = 0


def _new_any_messages() -> list[AnyMessage]:
    return []


# meiva:note
# Pending context (re)establishment consumed and cleared by `init_context`, which
# lays down the standing head, appends `tail`, and routes to `resume`.
# meiva:link meiva_harness/agent/docs/state.md
class ContextReset(BaseModel):
    tail: list[AnyMessage] = Field(default_factory=_new_any_messages)
    resume: NodeName = CLAIM


# meiva:note
# Preserves `("meiva_harness.agent.state_channels", "<Name>")` msgpack ext identities across
# existing checkpoints and `STATIC_CHECKPOINT_MSGPACK_TYPES`.
# meiva:link meiva_harness/agent/docs/state.md
for _cls in (
    AttachEntry,
    AttachState,
    CapabilitiesState,
    CompactState,
    ContextReset,
    MemoryState,
    SkillRecallState,
):
    _cls.__module__ = "meiva_harness.agent.state_channels"


__all__ = [
    "AttachEntry",
    "AttachState",
    "CapabilitiesState",
    "CompactState",
    "ContextReset",
    "MemoryState",
    "SkillRecallState",
    "memory_state_merge",
]
