# meiva:note
# An in-memory card store for the runner tests: the cached-card reads and card writes the runner
# makes, kept in a dict, so the hysteresis and rate-limit decisions are tested with no database.
# A write that refreshes the stamp takes the store's clock, as the table takes `now()`; a write
# that keeps it leaves the stored age, as `_UPSERT_KEEP_STAMP` does. Resets are kept in the JSON
# shape the table stores.
# meiva:link meiva_builtins/plugins/meiva_usage/card_store.py

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from meiva_builtins.plugins.meiva_usage.card_store import CachedCard
from meiva_builtins.plugins.meiva_usage.types import CardReading


@dataclass(frozen=True)
class StoredCard:
    value: str
    detail: str
    status: str
    updated_at: datetime
    updated_by: str
    resets: list[dict[str, str]] = field(default_factory=list)


def _wall_clock() -> datetime:
    return datetime.now(tz=UTC)


class MemoryCards:
    def __init__(self, clock: Callable[[], datetime] = _wall_clock) -> None:
        self.rows: dict[str, StoredCard] = {}
        self._clock = clock

    def seed(
        self,
        card_id: str,
        *,
        value: str,
        updated_at: datetime,
        resets: list[dict[str, str]] | None = None,
    ) -> None:
        self.rows[card_id] = StoredCard(
            value=value,
            detail="healthy",
            status="ok",
            updated_at=updated_at,
            updated_by="test",
            resets=[] if resets is None else resets,
        )

    def cached(self, card_id: str) -> CachedCard | None:
        row = self.rows.get(card_id)
        if row is None:
            return None
        return CachedCard(
            status=row.status, updated_at=row.updated_at, value=row.value, resets=row.resets
        )

    def write(
        self, card_id: str, reading: CardReading, *, updated_by: str, refresh_stamp: bool
    ) -> None:
        earlier = self.rows.get(card_id)
        stamp = self._clock() if refresh_stamp or earlier is None else earlier.updated_at
        self.rows[card_id] = StoredCard(
            value=reading.value,
            detail=reading.detail,
            status=reading.status,
            updated_at=stamp,
            updated_by=updated_by,
            resets=[reset.model_dump(mode="json") for reset in reading.resets],
        )

    def row(self, card_id: str) -> StoredCard:
        row = self.rows.get(card_id)
        assert row is not None, f"no card {card_id!r} was written"
        return row
