# meiva:link meiva_meta_harness/docs/agents/harness/recall.md
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from functools import partial

from base.agents.prompt.profile import INPUT_PROFILES, display_path
from base.agents.prompt.recall.query import recall_query
from base.agents.prompt.recall.skill_questions import (
    PEER_GATE_WORK,
    STATE_PREAMBLE,
    candidate_batches,
    peer_gate_state,
    pick_skills,
    skill_note_text,
    skill_questions,
)
from base.host.env.agent_slices import SkillRecall
from base.lm.decision_types import DecisionError
from base.log import logger

from ..provider.prompt_settings import AgentProfile
from .judge import Judge
from .recall_record import NOTHING_OFFERED, RecallOffer
from .skills import offerable_skills


async def recall_skills(
    conversation: Sequence[str],
    latest: str,
    *,
    config: AgentProfile,
    judge: Judge,
    seen: RecallOffer,
    peer: bool,
    gated: bool,
) -> tuple[str, RecallOffer] | None:
    """The note text naming the skills that fit the conversation, or `None` with nothing to offer.

    `peer` selects the peer threshold; `gated` first asks whether `latest` requests work at all.
    """
    settings = config.settings.slices.skill_recall
    candidates = [
        candidate
        for candidate in await asyncio.to_thread(
            offerable_skills,
            config.settings.slices.prompt,
            config.meiva_home,
            workspace=config.workspace,
            show=partial(display_path, home=config.user_home, harness=config.harness),
        )
        if candidate.identifier not in seen.skills
    ]
    query = recall_query(reversed(conversation))
    if not candidates or not query:
        return None
    if gated and not await _asks_for_work(latest, settings, judge):
        return None
    scores: dict[str, float] = {}
    try:
        scores = await judge.probabilities(
            STATE_PREAMBLE + query,
            [skill_questions(b) for b in candidate_batches(candidates, judge.spec.max_questions)],
            purpose="skill_recall",
            deadline=settings.skill_recall_deadline_seconds,
        )
    except* (DecisionError, TimeoutError) as failures:
        logger.warning("[skill-recall] skip: {}", _reasons(failures), event="skill_recall")
    if not scores:
        return None
    threshold = settings.skill_recall_peer_threshold if peer else settings.skill_recall_threshold
    picked = pick_skills(scores, threshold=threshold, limit=settings.skill_recall_max)
    logger.info(
        "[skill-recall] scored {} skills, offering {}",
        len(candidates),
        picked or "none",
        event="skill_recall",
        candidates=len(candidates),
        offered=picked,
    )
    if not picked:
        return None
    by_identifier = {candidate.identifier: candidate for candidate in candidates}
    profile = INPUT_PROFILES[config.harness]
    text = skill_note_text(
        [by_identifier[identifier] for identifier in picked],
        file_tool=profile.file_tool,
        skill_inspection=profile.skill_inspection,
    )
    return text, RecallOffer(skills=frozenset(picked), memory=NOTHING_OFFERED.memory)


# meiva:note
# Skips only a message that clearly reports or acknowledges. A failed gate lets the message through:
# an extra offer costs one line, a missed one costs a redo.
async def _asks_for_work(text: str, settings: SkillRecall, judge: Judge) -> bool:
    if not text.strip():
        return False
    answers: dict[str, float] = {}
    try:
        answers = await judge.probabilities(
            peer_gate_state(text, settings.skill_recall_peer_gate_max_chars),
            [{"work": PEER_GATE_WORK}],
            purpose="skill_recall_peer_gate",
            deadline=settings.skill_recall_peer_gate_deadline_seconds,
        )
    except* (DecisionError, TimeoutError) as failures:
        logger.warning(
            "[skill-recall] peer gate failed, scoring anyway: {}",
            _reasons(failures),
            event="skill_recall",
            stage="peer_gate",
            outcome="failed",
        )
    if not answers:
        return True
    passed = answers["work"] > settings.skill_recall_peer_gate_work_floor
    logger.info(
        "[skill-recall] peer gate {} (work={:.2f})",
        "passes" if passed else "skips",
        answers["work"],
        event="skill_recall",
        stage="peer_gate",
        outcome="passed" if passed else "skipped",
        work=answers["work"],
    )
    return passed


def _reasons(failures: BaseExceptionGroup[BaseException]) -> str:
    return "; ".join(f"{type(exc).__name__}: {exc}" for exc in failures.exceptions)
