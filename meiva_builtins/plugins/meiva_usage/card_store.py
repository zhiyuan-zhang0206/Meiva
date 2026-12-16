# meiva:note
# Where a collector keeps its cards between cycles. A cycle needs two things from that place: the
# cached reading of one card (to keep a fresh reading over a transient failure, or the last good
# reading over a rate limit) and the write of the card it settled on. The runner decides; this
# port only reads and writes, so the decisions are tested against an in-memory store and the
# `plugin_stats` table stays one implementation of it.
# meiva:link meiva_builtins/plugins/meiva_usage/README.md

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from base.db import Database
from base.db.rows import query_one
from base.packages.plugins.surface import stats
from meiva_builtins.plugins.meiva_usage.types import CardReading

__all__ = ["CachedCard", "CardStore", "PluginStatsCards"]

_PLUGIN = "meiva_usage"


# meiva:note
# The cached card, selected by its id. Every column is NOT NULL in `plugin_stats`, so a found row
# carries the reading snapshot; only a missing row means "nothing cached".
@dataclass(frozen=True)
class CachedCard:
    status: str
    updated_at: datetime
    value: str
    resets: list[dict[str, str]]


# meiva:note
# `refresh_stamp=False` keeps the stored age: the cycle restates the status or detail of a value it
# did not re-read, so the age the panel shows stays the data's.
class CardStore(Protocol):
    def cached(self, card_id: str) -> CachedCard | None: ...

    def write(
        self, card_id: str, reading: CardReading, *, updated_by: str, refresh_stamp: bool
    ) -> None: ...


# meiva:note
# The `plugin_stats` rows of this plugin, through the handle the schedule entry lent. The detail is
# capped at 500 characters here, where the row is written.
class PluginStatsCards:
    def __init__(self, db: Database) -> None:
        self._db = db

    def cached(self, card_id: str) -> CachedCard | None:
        with self._db.write_transaction() as conn:
            return query_one(
                conn,
                CachedCard,
                "SELECT status, updated_at, value, resets FROM plugin_stats "
                "WHERE plugin = %s AND id = %s",
                (_PLUGIN, card_id),
            )

    def write(
        self, card_id: str, reading: CardReading, *, updated_by: str, refresh_stamp: bool
    ) -> None:
        stats.upsert(
            self._db,
            plugin=_PLUGIN,
            id=card_id,
            value=reading.value,
            detail=reading.detail,
            status=reading.status,
            updated_by=updated_by,
            detail_cap=500,
            refresh_stamp=refresh_stamp,
            resets=reading.resets,
        )
