from __future__ import annotations

# meiva:link meiva_harness/agent/graph/docs/skill-recall.md
from collections.abc import Sequence

from base.agents.prompt.recall.skill_questions import RecallCandidate


def retained_candidates(
    candidates: Sequence[RecallCandidate],
    excluded: set[str] | frozenset[str],
) -> list[RecallCandidate]:
    return [candidate for candidate in candidates if candidate.identifier not in excluded]


def peer_gate_needed(*, has_recorded_skills: bool, has_assistant_reply: bool) -> bool:
    return has_recorded_skills or has_assistant_reply
