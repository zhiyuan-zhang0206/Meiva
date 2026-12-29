from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.question_render import reinjection_text
from base.agents.to_user.steps.model import AgentSteps
from base.agents.to_user.steps.render import steps_context_text
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.harness.values import NoteTag, OpenQuestion
from base.api_contracts.runtime.agent.agent_contract import Harness

from .note import render_note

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
    # Rows of the recent conversation that could not be read.
    unreadable: int = 0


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
) -> tuple[OpeningNote, ...]:
    notes: list[OpeningNote] = []
    if facts.letter is not None:
        notes.append(
            render_note(
                content=facts.letter,
                heading="Predecessor letter delivered by MMHR",
                tag=NoteTag.HARNESS_SWITCH,
                picked_up_at=now,
                created_at=now,
                inputs=inputs,
            )
        )
    steps = steps_context_text(facts.steps) or "Current steps: none."
    questions = (
        reinjection_text(facts.questions, source="read from your MMHR records")
        or "Open questions: none."
    )
    exchanges = "\n\n".join(
        _exchange_text(exchange) for exchange in facts.exchanges[-RECENT_EXCHANGES:]
    )
    unreadable = ""
    if facts.unreadable:
        rows, are = ("row", "is") if facts.unreadable == 1 else ("rows", "are")
        unreadable = (
            f"{facts.unreadable} timeline {rows} could not be read and {are} left out above.\n\n"
        )
    notes.append(
        render_note(
            content=(
                f"Previous harness: {facts.before.value}. Current harness: {facts.after.value}.\n"
                f"Why the previous stretch ended: {facts.reason}\n\n"
                f"{steps}\n\n{questions}\n\n"
                f"Recent human-visible exchanges:\n{exchanges or '(none)'}\n\n{unreadable}"
                f"Unprocessed inbox: {facts.pending_inbox}.\n"
                "Read the full conversation by paging meiva.self.timeline with its returned cursors."
            ),
            heading="Harness handoff from MMHR",
            tag=NoteTag.HARNESS_SWITCH,
            picked_up_at=now,
            created_at=now,
            inputs=inputs,
        )
    )
    return tuple(notes)
