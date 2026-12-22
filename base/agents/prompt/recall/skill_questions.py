# meiva:link meiva_meta_harness/docs/agents/harness/recall.md

from collections.abc import Mapping, Sequence
from typing import NamedTuple

from base.lm.decision_types import YesNo


class RecallCandidate(NamedTuple):
    identifier: str
    description: str
    target: str
    skill_md: str = ""


STATE_PREAMBLE = (
    "Recent conversation of an AI agent (oldest first; the last message is the latest "
    "request or trigger):\n\n"
)

QUESTION_TEMPLATE = (
    "Skill `meiva.skills.{identifier}` -- {description}\n\n"
    "Could loading this skill help the agent handle, scope, execute, or verify the "
    "latest request in the conversation?"
)
TRUE_IF = (
    "Yes: the skill's domain playbook, workflow, goal-contract guidance, or verification "
    "method is plausibly relevant to scoping, executing, or checking this request (prefer "
    "recalling a potentially helpful skill over missing it)."
)
FALSE_IF = (
    "No: the skill is clearly unrelated to the request's domain and work shape (for example "
    "a pure status acknowledgement, casual chat, or an unrelated integration)."
)


_FRAMING = (
    "Skills that match the current conversation, offered automatically. The descriptions "
    "are summaries; read a skill's `SKILL.md` file at the path shown with {file_tool} "
    "{inspection}before using the skill."
)

PEER_GATE_PREAMBLE = "One message another agent sent to this agent:\n\n"

PEER_GATE_WORK = YesNo(
    question=(
        "Does this message ask the recipient to do a concrete piece of work -- a new task, "
        "a fix, a review, an investigation, a delivery or a decision?"
    ),
    true_if="Yes: the message asks the recipient to act or decide.",
    false_if="No: the message only reports status, acknowledges, confirms, notifies or chats.",
)


def skill_questions(candidates: Sequence[RecallCandidate]) -> dict[str, YesNo]:
    return {
        c.identifier: YesNo(
            question=QUESTION_TEMPLATE.format(identifier=c.identifier, description=c.description),
            true_if=TRUE_IF,
            false_if=FALSE_IF,
        )
        for c in candidates
    }


def pick_skills(scores: Mapping[str, float], *, threshold: float, limit: int) -> list[str]:
    qualified = [identifier for identifier, score in scores.items() if score >= threshold]
    qualified.sort(key=lambda identifier: (-scores[identifier], identifier))
    return qualified[:limit]


def candidate_batches(
    candidates: Sequence[RecallCandidate], max_questions: int | None
) -> list[Sequence[RecallCandidate]]:
    if max_questions is None or len(candidates) <= max_questions:
        return [candidates]
    return [
        candidates[start : start + max_questions]
        for start in range(0, len(candidates), max_questions)
    ]


def index_entry(path: str, description: str, *, skill_md: str | None = None) -> str:
    loc = f" (`{skill_md}`)" if skill_md else ""
    return f"- `meiva.skills.{path}` — {description}{loc}"


def peer_gate_state(text: str, max_chars: int) -> str:
    return PEER_GATE_PREAMBLE + text.strip()[:max_chars]


def skill_note_text(
    candidates: Sequence[RecallCandidate],
    *,
    file_tool: str = "meiva.files.read",
    skill_inspection: str | None = "meiva.help(meiva.skills.<path>)",
) -> str:
    lines = [index_entry(c.target, c.description, skill_md=c.skill_md or None) for c in candidates]
    inspection = (
        "" if skill_inspection is None else f"(or inspect sub-skills with `{skill_inspection}`) "
    )
    return f"{_FRAMING.format(file_tool=file_tool, inspection=inspection)}\n\n" + "\n".join(lines)
