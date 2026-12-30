from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

# meiva:note
# The work an external CLI keeps running or has queued outside any turn: a background command, a
# background sub-agent, a timer or cron job the model set. The vocabulary is shared by the three
# adapters and by the host, so the host never names a harness: an adapter answers "what is
# pending" and the rest of the system only asks whether the answer is empty. A session holding
# any of it is not idle, whatever its turn state says, because closing its CLI would drop that work
# silently — see the decision.
# meiva:link base/lm/harness/docs/background-work.md


class BackgroundKind(StrEnum):
    COMMAND = "command"
    AGENT = "agent"
    TURN = "turn"
    CRON = "cron"
    WAKEUP = "wakeup"
    SCHEDULE = "schedule"


_DESCRIPTION_LIMIT = 120


# meiva:note
# One line the model can recognise its own work by: whitespace collapsed and cut, because the
# description is the only thing the agent is told about it. `until` is the wall-clock
# second (epoch) after which the item no longer counts as pending: a one-shot timer that has come
# due, a recurring cron past its 30-day expiry. None means the adapter knows no end.
# `item_id` and `started_at` are optional observation metadata. `scheduled_at` is a known actual
# fire time for a live timer, separate from the observation expiry in `until`.
# `parent_id` is the `item_id` of the sub-session that started the item; None means the session
# itself. `working` is for an AGENT item only: that sub-session runs in its own foreground. An
# AGENT item with nothing running below it and `working` False is not reported.
# `cron_expr` and `timezone` are optional schedule metadata for recurring cron items.
@dataclass(frozen=True, slots=True)
class BackgroundItem:
    kind: BackgroundKind
    description: str
    until: float | None = None
    item_id: str | None = None
    started_at: float | None = None
    scheduled_at: float | None = None
    working: bool = False
    parent_id: str | None = None
    cron_expr: str | None = None
    timezone: str | None = None

    def pending_at(self, now: float) -> bool:
        return self.until is None or self.until > now


@dataclass(frozen=True, slots=True)
class BackgroundWork:
    items: tuple[BackgroundItem, ...] = ()
    # Keep a resident peer when activity cannot be verified. Only actual items
    # can be published or named in a lost-work notice.
    unverified: bool = False

    def __bool__(self) -> bool:
        return bool(self.items) or self.unverified

    def pending_at(self, now: float) -> BackgroundWork:
        return BackgroundWork(
            tuple(item for item in self.items if item.pending_at(now)),
            unverified=self.unverified,
        )


def describe(text: str, *, limit: int = _DESCRIPTION_LIMIT) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"
