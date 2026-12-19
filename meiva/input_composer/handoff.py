from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from langchain_core.messages import HumanMessage

from base.agents.messages.kwargs import NoteTag
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.questions.model import OpenQuestion
from base.agents.questions.render import reinjection_text
from base.agents.to_user.steps.model import AgentSteps
from base.agents.to_user.steps.render import steps_context_text
from base.api_contracts.agent_contract import Harness

from .message import system_note_message

RECENT_EXCHANGES = 3
_EXCERPT_CHARS = 600


@dataclass(frozen=True, slots=True)
class HumanExchange:
    inbox_id: int
    human: str | None
    reply: str | None


@dataclass(frozen=True, slots=True)
class HandoffFacts:
    before: Harness
    after: Harness
    reason: str
    steps: AgentSteps
    questions: Sequence[OpenQuestion]
    exchanges: Sequence[HumanExchange]
    pending_inbox: int
    letter: str | None = None


def _excerpt(text: str) -> str:
    if len(text) <= _EXCERPT_CHARS:
        return text
    return text[:_EXCERPT_CHARS] + "…"


def _exchange_text(exchange: HumanExchange) -> str:
    lines = [f"Inbox #{exchange.inbox_id}"]
    if exchange.human is not None:
        lines.append(f"Human: {_excerpt(exchange.human)}")
    if exchange.reply is not None:
        lines.append(f"Visible reply: {_excerpt(exchange.reply)}")
    return "\n".join(lines)


def handoff_notes(
    facts: HandoffFacts, *, now: datetime, inputs: TimestampPolicy
) -> tuple[HumanMessage, ...]:
    notes: list[HumanMessage] = []
    if facts.letter is not None:
        notes.append(
            system_note_message(
                content=facts.letter,
                heading="Predecessor letter delivered by MMH",
                tag=NoteTag.HARNESS_SWITCH,
                picked_up_at=now,
                created_at=now,
                inputs=inputs,
            )
        )
    steps = steps_context_text(facts.steps) or "Current steps: none."
    questions = (
        reinjection_text(facts.questions, source="read from your MMH records")
        or "Open questions: none."
    )
    exchanges = "\n\n".join(
        _exchange_text(exchange) for exchange in facts.exchanges[-RECENT_EXCHANGES:]
    )
    notes.append(
        system_note_message(
            content=(
                f"Previous harness: {facts.before.value}. Current harness: {facts.after.value}.\n"
                f"Why the previous stretch ended: {facts.reason}\n\n"
                f"{steps}\n\n{questions}\n\n"
                f"Recent human-visible exchanges:\n{exchanges or '(none)'}\n\n"
                f"Unprocessed inbox: {facts.pending_inbox}.\n"
                "Read the full conversation by paging meiva.self.timeline with its returned cursors."
            ),
            heading="Harness handoff from MMH",
            tag=NoteTag.HARNESS_SWITCH,
            picked_up_at=now,
            created_at=now,
            inputs=inputs,
        )
    )
    return tuple(notes)
