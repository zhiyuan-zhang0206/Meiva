# meiva:note
# Pure Stage-2 `gemini-decision-2` rerank protocol: shared prompt builder,
# Google Decisions wire payload encoding, strict response validation, and
# deterministic ranking. Zero HTTPX imports so the memory-search daemon keeps
# its import graph clean.

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import PurePosixPath

from base.api_contracts.host.capabilities.memory_search import (
    EXCLUDED_MEMORY_BASENAMES,
    MemoryContextBlock,
    RerankCandidate,
    RerankHit,
)
from base.host.boundary.json_values import is_object_dict

DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISIONS_MODEL = "gemini-decision-2"

_SHARED_INSTRUCTIONS_BASE = (
    "You are judging whether each candidate memory document [C{i}] is needed for THIS concrete "
    "conversation turn/task.\n"
    "Score HIGH only if the candidate provides specific facts, concrete rules, technical "
    "constraints, runbook procedures, or error resolutions needed for THIS specific task or topic.\n"
    "Score LOW if the candidate merely states a broad, always-true user profile/persona or "
    "general collaboration/communication-style principle that applies to every conversation; "
    "if the turn is a casual greeting or acknowledgment; if it only shares superficial keywords; "
    "or if it is superseded or retired by a newer ruling"
)
_SHARED_INSTRUCTIONS_NO_CONTEXT = f"{_SHARED_INSTRUCTIONS_BASE}."
_SHARED_INSTRUCTIONS_WITH_CONTEXT = (
    f"{_SHARED_INSTRUCTIONS_BASE}; OR if the needed information is already covered by "
    "<already_in_context_memory>."
)

_TRUE_DESC_WITH_CONTEXT = (
    "Yes: supplies new, concrete, task-specific facts, rules, constraints, procedures, or error "
    "resolutions needed for this turn that are not already covered by <already_in_context_memory>."
)
_FALSE_DESC_WITH_CONTEXT = (
    "No: broad persona/style note, casual greeting, superficial keyword overlap, superseded "
    "ruling, or already covered by <already_in_context_memory>."
)

_TRUE_DESC_NO_CONTEXT = (
    "Yes: supplies concrete, task-specific facts, rules, constraints, procedures, or error "
    "resolutions needed for this turn."
)
_FALSE_DESC_NO_CONTEXT = (
    "No: broad persona/style note, casual greeting, superficial keyword overlap, or superseded "
    "ruling."
)


class DecisionRerankError(RuntimeError):
    """Raised when Stage-2 `gemini-decision-2` reranking fails or returns malformed data."""


def _visible_context_blocks(
    context_blocks: Sequence[MemoryContextBlock],
) -> tuple[MemoryContextBlock, ...]:
    return tuple(
        block
        for block in context_blocks
        if PurePosixPath(block.path).name not in EXCLUDED_MEMORY_BASENAMES
    )


def build_rerank_state(
    query: str,
    candidates: Sequence[RerankCandidate],
    *,
    context_blocks: Sequence[MemoryContextBlock] = (),
) -> str:
    """Build the single shared Decision 2 text state for all candidates."""
    visible_blocks = _visible_context_blocks(context_blocks)
    instructions = (
        _SHARED_INSTRUCTIONS_WITH_CONTEXT if visible_blocks else _SHARED_INSTRUCTIONS_NO_CONTEXT
    )
    sections = [
        instructions,
        f"<conversation_query>\n{query}\n</conversation_query>",
    ]
    if visible_blocks:
        rendered_blocks = "\n".join(
            f'<memory_block path="{block.path}">\n{block.snippet}\n</memory_block>'
            for block in visible_blocks
        )
        sections.append(
            f"<already_in_context_memory>\n{rendered_blocks}\n</already_in_context_memory>"
        )
    rendered_candidates: list[str] = []
    for index, candidate in enumerate(candidates, start=1):
        lines = [f"[C{index}] path: {candidate.path}"]
        if candidate.description:
            lines.append(f"description: {candidate.description}")
        if candidate.snippet:
            lines.append(f"chunk:\n{candidate.snippet}")
        rendered_candidates.append("\n".join(lines))
    sections.append(
        "<candidate_memory_documents>\n"
        + "\n\n".join(rendered_candidates)
        + "\n</candidate_memory_documents>"
    )
    return "\n\n".join(sections)


def build_rerank_payload(
    query: str,
    candidates: Sequence[RerankCandidate],
    *,
    context_blocks: Sequence[MemoryContextBlock] = (),
    model: str = DECISIONS_MODEL,
) -> dict[str, object]:
    """Build the single-request Google Decisions API JSON body for up to 20 candidates."""
    visible_blocks = _visible_context_blocks(context_blocks)
    has_context = bool(visible_blocks)
    state = build_rerank_state(query, candidates, context_blocks=visible_blocks)
    questions: dict[str, dict[str, object]] = {}
    for index, candidate in enumerate(candidates):
        display_idx = index + 1
        if has_context:
            instructions = (
                f"Does candidate [C{display_idx}] ({candidate.path}) supply NEW, task-specific "
                "information needed for THIS concrete turn that is not already covered by "
                "<already_in_context_memory>?"
            )
            true_desc = _TRUE_DESC_WITH_CONTEXT
            false_desc = _FALSE_DESC_WITH_CONTEXT
        else:
            instructions = (
                f"Does candidate [C{display_idx}] ({candidate.path}) supply task-specific "
                "information needed for THIS concrete turn?"
            )
            true_desc = _TRUE_DESC_NO_CONTEXT
            false_desc = _FALSE_DESC_NO_CONTEXT
        questions[f"q{index}"] = {
            "type": "noul",
            "instructions": instructions,
            "criteria": {
                "true_description": true_desc,
                "false_description": false_desc,
            },
        }
    return {
        "model": model,
        "input": [{"type": "text", "text": state}],
        "questions": questions,
    }


def _finite_probability(value: object, wire_id: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise DecisionRerankError(f"Decision 2 answer {wire_id!r}.noul is not a number: {value!r}")
    try:
        prob = float(value)
    except OverflowError as exc:
        raise DecisionRerankError(f"Decision 2 answer {wire_id!r}.noul is not finite") from exc
    if not math.isfinite(prob) or not 0.0 <= prob <= 1.0:
        raise DecisionRerankError(
            f"Decision 2 answer {wire_id!r}.noul must be in [0, 1], got {prob!r}"
        )
    return prob


def parse_rerank_probabilities(body: object, candidate_count: int) -> list[float]:
    """Validate and extract `noul` probabilities in candidate order `q0..q{n-1}`."""
    if not is_object_dict(body):
        raise DecisionRerankError("Decision 2 response body is not a JSON object")
    answers: object = body.get("answers")
    if not is_object_dict(answers):
        raise DecisionRerankError("Decision 2 response answers is not an object")
    expected_keys = [f"q{index}" for index in range(candidate_count)]
    expected_set = set(expected_keys)
    missing = [key for key in expected_keys if key not in answers]
    unknown = sorted(answers.keys() - expected_set)
    if missing or unknown:
        raise DecisionRerankError(
            f"Decision 2 answer keys mismatch: missing={missing}, unknown={unknown}"
        )
    probabilities: list[float] = []
    for wire_id in expected_keys:
        answer: object = answers[wire_id]
        if not is_object_dict(answer):
            raise DecisionRerankError(f"Decision 2 answer {wire_id!r} is not an object")
        if answer.get("type") != "noul":
            raise DecisionRerankError(
                f"Decision 2 answer {wire_id!r} has type {answer.get('type')!r}, expected 'noul'"
            )
        probabilities.append(_finite_probability(answer.get("noul"), wire_id))
    return probabilities


def rank_candidates(
    candidates: Sequence[RerankCandidate], probabilities: Sequence[float]
) -> list[RerankHit]:
    """Sort candidates by Decision 2 probability descending, tie-broken by cosine descending."""
    if len(candidates) != len(probabilities):
        raise DecisionRerankError(
            f"Decision 2 returned {len(probabilities)} probabilities for {len(candidates)} candidates"
        )
    ordered = sorted(
        enumerate(zip(candidates, probabilities, strict=True)),
        key=lambda item: (-item[1][1], -item[1][0].cosine, item[0]),
    )
    return [
        RerankHit(path=candidate.path, score=prob, cosine=candidate.cosine)
        for _index, (candidate, prob) in ordered
    ]
