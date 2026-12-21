# meiva:note
# The meiva_memory feature's graph contributions: context notes, prompt section and recall hook.
# They are wired by `meiva_harness/features/registry.py`; the SDK namespace `meiva.memory` is the
# framework module `meiva/memory.py` and loads in every process, including exec children.

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping
from dataclasses import replace

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from base.api_contracts.harness.model.operations import ModelFacts
from base.host.env.agent_slices import AgentSlices
from base.log import logger
from base.paths import memory_dir
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import ContextNote, FeatureContributions, PromptSection
from meiva_builtins.features.memory.preparation.recall import (
    recall_context_blocks,
    recall_delta,
    recall_exclusions,
)
from meiva_harness.agent.graph.hooks.compact import auto_compact_will_fire
from meiva_harness.agent.graph.recall.memory_recall import PassiveRecall, passive_memory_recall
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.messages import tail_has_recallable_inbound
from meiva_harness.agent.state import AgentState, MemoryState
from meiva_harness.input_composer.prompt.context_notes import (
    RANK_CLUSTER_MEMORY,
    RANK_INHERITED_MEMORY,
    RANK_PER_AGENT_MEMORY,
)
from meiva_harness.input_composer.prompt.system_prompt import RANK_MEMORY_DISCIPLINE
from meiva_harness.lm.catalog import require_model_catalog

from .inheritance.inherit import inherited_memory_note
from .notes import memory_index_note, per_agent_memory_note

# The two memory indexes are declared in `contribute()` below, so `init_context` lays them down
# with the framework's notes whenever a window is established. The ranks pin them into the
# reading order the framework documents (see the rank scale in `context_notes.py`): the shared
# index right after the exec-timeout note, the per-agent index right after the agent-id note.
#

# ── Memory discipline (system prompt section) ──────────────────────────

# The write discipline both stores share. It is fixed text — the same bytes for
# every agent on every turn — so it belongs in the system prompt, not in a note
# beside the indexes: an index carries content that changes as the agent writes,
# this does not.
_DISCIPLINE = (
    "# Remembering across sessions\n\n"
    "Use Meiva memory for durable notes. Do not read or write the harness's built-in memory.\n\n"
    "- **Three scopes.** Shared memory (meiva.memory.SHARED_PATH) holds reusable rules "
    "and rule for the cluster. Personal memory (meiva.memory.PERSONAL_PATH) "
    "holds your own durable context across sessions and compactions. Put domain rules "
    "for descendants in `INHERIT.md` in your personal memory folder. Descendants "
    "inherit it automatically. When unsure, use personal memory.\n"
    "- **What to write.** Save reusable, durable rules, preferences, and environment "
    "facts. Save corrections and newly learned hard environment facts in the same "
    "turn. A reply alone does not save them. Keep live status and branch or PR "
    "inventories in their operational records.\n"
    "- **Maintain existing notes.** Check for duplicates before writing. Correct or "
    "delete stale or wrong entries in place in the same turn. Write free-form "
    "plain Markdown. Dream consolidation handles organization and metadata.\n"
    "- **Verify against the source.** Prefer self-verifying sources (code, runtime, "
    "database, filesystem) over declared documentation (AGENTS.md, docs), and "
    "documentation over memory snapshots. Record the path, command, or commit "
    "used to verify repo facts. When sources conflict, check the self-verifying "
    "source and correct the stale memory."
)


def memory_discipline_section(slices: AgentSlices, *, catalog: ModelFacts) -> str:
    """Toggle via the agent setting prompt_memory_behavior_enabled (
    MEIVA_SYSTEM_PROMPT_MEMORY, default on). Empty when both stores are switched
    off — with nothing to write to, the discipline would describe a capability
    the agent does not have. The mechanics of reading/writing/searching live in
    the meiva.memory SDK docstrings and the two index notes, so this section
    deliberately does not repeat them."""
    from base.api_contracts.harness.model.model_catalog import resolve_setting

    if not resolve_setting(
        "prompt_memory_behavior_enabled",
        model=slices.brain.llm_model,
        models=catalog.models,
        explicit=slices.read("agent", "prompt_memory_behavior_enabled"),
    ):
        return ""
    if not (
        slices.read("agent", "memory_index_inject_enabled")
        or slices.read("agent", "memory_per_agent_inject_enabled")
    ):
        return ""
    return _DISCIPLINE


# ── Passive memory recall hook ─────────────────────────────────────────


class _PassiveMemoryRecallHook(Hook):
    """Before an LLM turn, search the memory pool on the recent conversation and
    inject the notes that clear the score threshold as a note.

    No-op (returns None) when the feature is disabled, when the tail has no
    recallable inbound (only shell wake-ups or historical watcher messages),
    when auto-compact would replace messages this same turn
    (deferring avoids two before_llm hooks writing `messages` in one pass), or
    when recall finds nothing new to add. After a compaction it also replaces the
    window's record of injected notes, with or without a note: the compaction
    summarized them away, so they are neither excluded from the search nor counted
    against the gateway's `exclude` limit.

    The whole recall pass runs under `memory_recall_deadline_seconds`: recall
    is an enhancement sitting in front of the turn's first LLM call, so a
    congested gateway (a fleet wake queueing searches behind the search
    endpoint's semaphore) must degrade to "no recall this turn" instead of
    stalling the turn for the gateway's full queue time. The next turn retries.
    """

    async def __call__(
        self,
        state: AgentState,
        runtime: Runtime[MeivaContext],
        _config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        agent = runtime.context.require_agent()
        if not agent.memory.passive_memory_recall_enabled:
            return None

        version = state.compact.version
        injected = recall_exclusions(state.memory.injected_paths, state.memory.window, version)
        blocks = recall_context_blocks(state.memory.injected_blocks, state.memory.window, version)
        recall = await self._recall(state, runtime, injected=injected, blocks=blocks)
        paths = recall_delta(state.memory.window, version, None if recall is None else recall.paths)
        if paths is None:
            return None
        delta: dict[str, object] = {
            "memory": MemoryState(
                injected_paths=set(paths),
                injected_blocks=dict(recall.blocks) if recall is not None else {},
                window=version,
            )
        }
        if recall is not None:
            delta["messages"] = [recall.note]
        return delta

    async def _recall(
        self,
        state: AgentState,
        runtime: Runtime[MeivaContext],
        *,
        injected: Collection[str],
        blocks: Mapping[str, str],
    ) -> PassiveRecall | None:
        agent = runtime.context.require_agent()
        if not tail_has_recallable_inbound(state.messages):
            return None

        if auto_compact_will_fire(
            state, agent, catalog=require_model_catalog(runtime.context.require_catalog())
        ):
            logger.info(
                "[{label}] {body}",
                label="passive-recall",
                body="defer: auto-compact predicted, skipping recall this turn",
                event="passive_recall",
            )
            return None

        deadline = agent.memory.memory_recall_deadline_seconds
        try:
            return await asyncio.wait_for(
                passive_memory_recall(
                    state.messages,
                    injected_paths=injected,
                    injected_blocks=blocks,
                    agent=agent,
                    context=runtime.context,
                    memory_root=memory_dir(home=runtime.context.require_meiva_home()),
                ),
                timeout=deadline,
            )
        except TimeoutError:
            logger.info(
                "[{label}] {body}",
                label="passive-recall",
                body=(
                    f"skip: recall exceeded its {deadline:g}s deadline — "
                    "proceeding with no recall this turn"
                ),
                event="passive_recall",
            )
            return None


passive_memory_recall_before_llm = _PassiveMemoryRecallHook()


def standing_context() -> FeatureContributions:
    """Memory sections and notes rebuilt at window establishment."""
    return FeatureContributions(
        system_prompt_sections=(
            PromptSection(memory_discipline_section, rank=RANK_MEMORY_DISCIPLINE, portable=True),
        ),
        context_notes=(
            ContextNote(memory_index_note, rank=RANK_CLUSTER_MEMORY),
            ContextNote(per_agent_memory_note, rank=RANK_PER_AGENT_MEMORY),
            ContextNote(inherited_memory_note, rank=RANK_INHERITED_MEMORY),
        ),
    )


def contribute() -> FeatureContributions:
    """What this feature declares for the agent runtime."""
    return replace(standing_context(), before_turn=(passive_memory_recall_before_llm,))
