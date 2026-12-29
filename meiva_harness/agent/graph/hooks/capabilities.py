"""The drift check that keeps the `# Capabilities` index honest between builds.

`# Capabilities` is rendered into the SystemMessage, and `init_context` lays that
message down only when a context window is established — an agent's first wake,
and the turn after each compaction. `meiva.skills` underneath it is an uncached
filesystem scan. So the index is a snapshot of something live, and a skill
installed mid-window is reachable by name while absent from the one listing the
prompt tells the agent to match every task against — until a compaction happens
to rebuild the prompt.

The gap closes against the snapshot `init_context` records (`state.capabilities`):
before each LLM call — the moment the agent reads its index — the live index
membership is diffed against that record, and whatever appeared since is named in
one system note using the same line shape the index uses. Drift is the trigger,
not a timer, and the snapshot advances with the note, so one install produces one
note regardless of who installed it: this agent's own code, another agent on the
box, or a user running `meiva skill install`.

A narrowed agent (`skills_to_inject_into_system_prompt` naming specific skills
rather than `*`) is served by the same diff without a special case — membership
is whatever the configured list resolves to, so a name that resolved to nothing
at build time and resolves now is drift, while a skill outside the list never
becomes drift and the narrowing holds.

The note is suppressed in container/eval runs that have no standing context,
and on any turn a compaction is
about to replace the window — see the defer in `__call__`, which is what keeps
this hook from destroying the compaction it rides along with.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from base.agents.prompt.capabilities import new_skills_note_text
from base.agents.prompt.skill_selection import index_drift, skill_identifiers
from base.log import logger
from meiva_harness.agent import state as _state
from meiva_harness.agent.graph.hooks.compact import auto_compact_will_fire
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.messages import NoteTag, harness_note_message
from meiva_harness.agent.state import CapabilitiesState
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.input_composer.prompt.sdk_adapter import skill_view
from meiva_harness.lm.catalog import require_model_catalog


class _NewlyInstalledSkillsHook(Hook):
    """before_llm: name the skills that appeared since the standing index was
    built, and advance the snapshot so each one is named once.

    No-op (returns None) on the common path where nothing changed — one skill
    scan per turn, which is filesystem-only and orders of magnitude under the
    LLM call it precedes.
    """

    async def __call__(
        self,
        state: _state.AgentState,
        runtime: Runtime[HarnessContext],
        _config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        if not runtime.context.builds_standing_context():
            # An eval's context is deterministic and excludes live skill drift.
            return None

        if auto_compact_will_fire(
            state,
            runtime.context.require_agent(),
            catalog=require_model_catalog(runtime.context.require_catalog()),
        ):
            # Not politeness — the only safe move. Compaction writes
            # `RemoveMessage(REMOVE_ALL)` on this same `messages` channel and
            # detours to `init_context`, whose sole trigger is an EMPTY channel.
            # `add_messages` applies the wipe and THEN the append, so a note
            # written in this pass is the one thing that survives it:
            # `init_context` would read that single note as an intact history,
            # take the pass-through branch, drop the parked summary, and never
            # lay down the SystemMessage — the agent would run the whole next
            # window on one orphan note. Staying quiet costs nothing, because
            # the compaction rebuilds `# Capabilities` from the catalog that
            # now contains these skills and re-snapshots.
            logger.info(
                "[capabilities] defer: auto-compact predicted, skipping the drift note this turn"
            )
            return None

        known = state.capabilities.indexed
        drift = index_drift(
            known if known is not None else set(),
            skill_view(
                runtime.context.require_agent().prompt,
                home=runtime.context.require_meiva_home(),
                user_home=runtime.context.require_user_home(),
                workspace=runtime.context.agent_workspace()
                if runtime.context.identity and runtime.context.identity.agent_id
                else None,
            ),
        )
        if known is None:
            # No snapshot for this window — a checkpoint written before the
            # field existed. Adopt the live catalog as the baseline silently:
            # see `CapabilitiesState` for why announcing it instead would be
            # worse than saying nothing.
            return {"capabilities": CapabilitiesState(indexed=drift.identifiers)}
        if not drift.added:
            return None

        added = skill_identifiers(drift.added)
        logger.info(
            "[capabilities] {} skill(s) installed since the index was built: {}",
            len(added),
            ", ".join(added),
        )
        # The note rides the `messages` channel, whose add_messages reducer lets
        # a sibling hook co-write it without the runner's clash guard firing. A
        # compaction is the sibling that matters, and merging with it is NOT
        # safe — hence the defer above, which is why control only reaches here on
        # a turn that keeps its history.
        now = runtime.context.require_clock().now()
        return {
            "messages": [
                harness_note_message(
                    content=new_skills_note_text(drift.added),
                    tag=NoteTag.NEW_SKILLS,
                    picked_up_at=now,
                    created_at=now,
                    inputs=runtime.context.timestamp_policy(),
                )
            ],
            "capabilities": CapabilitiesState(indexed=drift.identifiers),
        }


# Module-level singleton — the instance `framework_hooks()` hands the graph build.
newly_installed_skills = _NewlyInstalledSkillsHook()
