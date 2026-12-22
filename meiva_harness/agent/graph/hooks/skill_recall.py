from __future__ import annotations

import asyncio

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import Overwrite

from base.agents.prompt.capabilities import RecallCandidate, recall_candidates
from base.host.env.agent_slices import AgentSlices
from base.log import logger
from meiva.support.context import MeivaContext
from meiva_harness.agent import state as _state
from meiva_harness.agent.graph.hooks.compact import auto_compact_will_fire
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.messages import last_agent_inbound_text, tail_has_skill_recall_inbound
from meiva_harness.agent.state import SkillRecallState
from meiva_harness.input_composer.prompt.live import skill_view
from meiva_harness.input_composer.recall.skill_recall import (
    SkillRecall,
    peer_gate_passes,
    recall_skills,
)
from meiva_harness.input_composer.recall.skills import peer_gate_needed, retained_candidates
from meiva_harness.lm.catalog import require_model_catalog

_LABEL = "skill-recall"


# meiva:link meiva_harness/agent/graph/docs/skill-recall.md
class SkillRecallHook(Hook):
    # meiva:note
    # No-op when the feature is off, in an eval run, when the tail holds no person or schedule
    # inbound (or, with peer messages on, no peer message the peer gate passes), when
    # auto-compact is predicted, when every candidate is already read, offered or preloaded,
    # when the call fails or exceeds its deadline, or when no skill reaches the threshold. A
    # compaction resets the window record with or without a note.
    async def __call__(
        self,
        state: _state.AgentState,
        runtime: Runtime[MeivaContext],
        config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        agent = runtime.context.require_agent()
        if not agent.skill_recall.skill_recall_enabled:
            return None

        version = state.compact.version
        update: dict[str, object] = {}
        read: set[str] = set(state.skill_reads)
        prompted: set[str] = set(state.skill_recall.prompted)
        if version > state.skill_recall.window:
            # A compaction summarized away the earlier note and the earlier reads.
            read, prompted = set[str](), set[str]()
            update["skill_reads"] = Overwrite([])
            update["skill_recall"] = SkillRecallState(window=version)

        candidates = await self._candidates(state, runtime, agent, config, read | prompted)
        recall = await self._offer(state, runtime, config, candidates) if candidates else None
        if recall is not None:
            update["messages"] = [recall.note]
            update["skill_recall"] = SkillRecallState(
                prompted=prompted | recall.identifiers, window=version
            )
        return update or None

    # meiva:note
    # Everything that can make an offer impossible is decided before any model call:
    # candidates can be exhausted for a whole window, and a predicted auto-compact would wipe
    # the note this turn. Paying the peer gate first would spend one request per inbound on a
    # session that can no longer be offered anything.
    # meiva:link meiva_harness/agent/graph/docs/skill-recall.md
    async def _candidates(
        self,
        state: _state.AgentState,
        runtime: Runtime[MeivaContext],
        agent: AgentSlices,
        config: RunnableConfig,
        excluded: set[str],
    ) -> list[RecallCandidate]:
        del config
        candidates = retained_candidates(
            recall_candidates(
                skill_view(
                    agent.prompt,
                    home=runtime.context.require_meiva_home(),
                    environ=runtime.context.require_environ(),
                )
            ),
            excluded,
        )
        if not candidates:
            return []
        catalog = require_model_catalog(runtime.context.require_catalog())
        if auto_compact_will_fire(state, agent, catalog=catalog):
            logger.info(
                "[{label}] {body}",
                label=_LABEL,
                body="defer: auto-compact predicted, skipping skill recall this turn",
                event="skill_recall",
            )
            return []
        if tail_has_skill_recall_inbound(state.messages):
            return candidates
        if not agent.skill_recall.skill_recall_peer_messages:
            return []
        peer_text = last_agent_inbound_text(state.messages)
        if peer_text is None:
            return []
        if not peer_gate_needed(
            has_recorded_skills=bool(state.skill_recall.prompted or state.skill_reads),
            has_assistant_reply=any(isinstance(m, AIMessage) for m in state.messages),
        ):
            return candidates
        passed = await peer_gate_passes(
            peer_text,
            agent=agent,
            catalog=catalog,
            keys=runtime.context.require_provider_keys(),
            agent_id=runtime.context.require_agent_id(),
            now=runtime.context.require_clock().now,
        )
        return candidates if passed else []

    async def _offer(
        self,
        state: _state.AgentState,
        runtime: Runtime[MeivaContext],
        config: RunnableConfig,
        candidates: list[RecallCandidate],
    ) -> SkillRecall | None:
        del config
        agent = runtime.context.require_agent()
        catalog = require_model_catalog(runtime.context.require_catalog())
        deadline = agent.skill_recall.skill_recall_deadline_seconds
        try:
            return await asyncio.wait_for(
                recall_skills(
                    state.messages,
                    candidates,
                    agent=agent,
                    catalog=catalog,
                    keys=runtime.context.require_provider_keys(),
                    agent_id=runtime.context.require_agent_id(),
                    peer_turn=not tail_has_skill_recall_inbound(state.messages),
                    created_at=runtime.context.require_clock().now(),
                    inputs=runtime.context.timestamp_policy(),
                ),
                timeout=deadline,
            )
        except TimeoutError:
            logger.info(
                "[{label}] {body}",
                label=_LABEL,
                body=f"skip: recall exceeded its {deadline:g}s deadline, no skill note this turn",
                event="skill_recall",
            )
            return None
