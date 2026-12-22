"""What one Agent's current context window has already been offered by Recall."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from uuid import UUID


@dataclass(frozen=True, slots=True)
class RecallOffer:
    """Recall notes for one input, and the skills and memory passages they name."""

    notes: tuple[str, ...] = ()
    skills: frozenset[str] = frozenset()
    memory: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __or__(self, later: RecallOffer) -> RecallOffer:
        return RecallOffer(
            self.notes + later.notes,
            self.skills | later.skills,
            MappingProxyType({**self.memory, **later.memory}),
        )


NOTHING_OFFERED = RecallOffer()


# meiva:note
# Held in Host memory and keyed by Agent, so it outlives a harness session that closes while idle. A
# Host restart forgets it, which can repeat one offer per skill or note. The caller adds an offer
# when the harness accepts the input that carried it and clears the record when the harness accepts
# standing context, because that starts a new window.
# meiva:link docs/decisions/agents/context/recall/2026-12-22-mmh-owns-standing-context-and-recall.md
class RecallRecords:
    def __init__(self) -> None:
        self._offered: dict[UUID, RecallOffer] = {}

    def seen(self, agent: UUID) -> RecallOffer:
        return self._offered.get(agent, NOTHING_OFFERED)

    def add(self, agent: UUID, offer: RecallOffer) -> None:
        self._offered[agent] = replace(self.seen(agent) | offer, notes=())

    def clear(self, agent: UUID) -> None:
        _ = self._offered.pop(agent, None)
