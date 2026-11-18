# meiva:note
# `plugin_stats` — the runtime values behind declared status-panel cards.
# A plugin's status cards are declared in its manifest (`contributions.ui.stats`,
# validated by `base/packages/plugins/surface/ui_contributions.py`): identity and label only.
# The value is runtime data — written by the plugin's own code (an agent-process
# refresh hook, a daemon, a manual run) through `upsert()` here, keyed by
# `(plugin, id)`, and read into `GET /api/stats/dashboard`, where the console
# joins it against the declaration.
#
# Declared-but-valueless is a legitimate state: a declared card with no row
# renders as an explicit empty state, which is what lets the card exist before a
# credential or a first refresh does. Failure, by contrast, is not silence: a
# refresh that cannot read its source writes `status="error"` with the reason in
# `detail`, and a value that stops being refreshed keeps its row so `updated_at`
# ages visibly in the panel.
#
# Writers need INSERT/UPDATE/SELECT on the table (the runner grant lives in the
# plugin-stats migration and in `base/cluster/provision.py`); the gateway
# reads with its own (owner) connection.
# meiva:link gateway/cluster/docs/ops-surfaces.md

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from psycopg import Connection
from psycopg.rows import TupleRow, class_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from base.db import Database
from base.packages.plugins.flags import read_declared_flag
from base.packages.plugins.surface.stats_types import StatReset

# The status vocabulary. There is deliberately no "empty": a card with no row
# IS the empty state, and a second spelling of it would be a second fact.
STATUSES = ("ok", "warn", "error")

# Display text, not storage text: the console shows these verbatim in a
# sidebar card, so the caps are what keep one runaway error message from
# becoming the panel. `value` stays glanceable; `detail` carries the rest.
# The identity and value caps stay constants (an earlier task exception inventory)
# — they bound structural strings
# (plugin/id/updated_by names, the one-glance value), not prose. The detail
# cap is the one free-text bound worth tuning per cluster and is cluster
# config: display.plugin_stats_max_detail_chars (default 500).
MAX_PLUGIN_CHARS = 64
MAX_ID_CHARS = 64
MAX_VALUE_CHARS = 120
MAX_UPDATED_BY_CHARS = 64


_UPSERT = """
INSERT INTO plugin_stats (plugin, id, value, detail, status, updated_at, updated_by, resets)
VALUES (%s, %s, %s, %s, %s, now(), %s, %s)
ON CONFLICT (plugin, id) DO UPDATE SET
    value = EXCLUDED.value,
    detail = EXCLUDED.detail,
    resets = EXCLUDED.resets,
    status = EXCLUDED.status,
    updated_at = now(),
    updated_by = EXCLUDED.updated_by
"""

# meiva:note
# The same write that leaves an existing row's `updated_at` alone: a new row still takes `now()`.
_UPSERT_KEEP_STAMP = """
INSERT INTO plugin_stats (plugin, id, value, detail, status, updated_at, updated_by, resets)
VALUES (%s, %s, %s, %s, %s, now(), %s, %s)
ON CONFLICT (plugin, id) DO UPDATE SET
    value = EXCLUDED.value,
    detail = EXCLUDED.detail,
    resets = EXCLUDED.resets,
    status = EXCLUDED.status,
    updated_by = EXCLUDED.updated_by
"""

_SELECT_ALL = (
    "SELECT plugin, id, value, detail, status, updated_at, updated_by, resets "
    "FROM plugin_stats ORDER BY plugin, id"
)


@dataclass(frozen=True)
class PluginStatRow:
    """One card's current value, as read for the dashboard response.

    `id` is the declared card id the console joins on; a row whose id matches
    no declared card is simply never rendered.
    """

    plugin: str
    id: str
    value: str
    detail: str | None
    status: str
    updated_at: datetime
    updated_by: str | None
    resets: list[dict[str, str]] = field(default_factory=list)


def _text(value: object, what: str, *, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"plugin_stats {what}: expected a non-empty string; got {value!r}")
    if len(value) > limit:
        raise ValueError(
            f"plugin_stats {what}: {len(value)} characters exceeds the {limit}-character cap"
        )
    return value


# meiva:note
# `refresh_stamp=False` keeps an existing row's `updated_at`: the caller restates the status or
# detail of a value it did not re-read (a rate-limited refresh that keeps the last good reading),
# so the age the panel shows stays the age of the data.
def upsert(
    db: Database,
    *,
    plugin: str,
    id: str,
    value: str,
    detail: str | None = None,
    status: str = "ok",
    updated_by: str | None = None,
    detail_cap: int | None = None,
    refresh_stamp: bool = True,
    resets: Sequence[StatReset] = (),
) -> None:
    """Write (or refresh) one card's value — last write wins.

    `id` must be the id of a card the plugin declares in its manifest; the
    writer cannot check that (the manifest is not its input), so the join in
    the console is the authority and a mismatched id renders as nothing.

    `updated_by` is the machine the value was read on — meaningful in a fleet
    where more than one host may write the same card.

    `db` is the handle the caller's composition root holds.
    """
    name = _text(plugin, "plugin", limit=MAX_PLUGIN_CHARS)
    card = _text(id, "id", limit=MAX_ID_CHARS)
    shown = _text(value, "value", limit=MAX_VALUE_CHARS)
    if detail is not None:
        if detail_cap is None:
            raw_cap = read_declared_flag(
                "display.plugin_stats_max_detail_chars",
                ("display.plugin_stats_max_detail_chars",),
            )
            cap = raw_cap if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) else 500
        else:
            cap = detail_cap
        detail = _text(detail, "detail", limit=cap)
    if status not in STATUSES:
        raise ValueError(f"plugin_stats status: {status!r} is not one of {', '.join(STATUSES)}")
    if updated_by is not None:
        updated_by = _text(updated_by, "updated_by", limit=MAX_UPDATED_BY_CHARS)

    with db.write_transaction() as conn:
        sql = _UPSERT if refresh_stamp else _UPSERT_KEEP_STAMP
        conn.execute(
            sql,
            (
                name,
                card,
                shown,
                detail,
                status,
                updated_by,
                Jsonb([reset.model_dump(mode="json") for reset in resets]),
            ),
        )


# meiva:note
# Every card value, ordered by `(plugin, id)` — a stable read order. Unfiltered on purpose: which
# cards are declared is the caller's knowledge (the manifests), not this table's, so a row whose
# card was never declared (or whose plugin is now gone) is for the caller to drop; the status
# dashboard does, against the enabled plugins' declarations. `pool` is the caller's.
def read_all(pool: ConnectionPool[Connection[TupleRow]]) -> list[PluginStatRow]:
    with pool.connection() as conn, conn.cursor(row_factory=class_row(PluginStatRow)) as cur:
        cur.execute(_SELECT_ALL)
        return cur.fetchall()
