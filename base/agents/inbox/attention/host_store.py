# meiva:note
# The attention data a host runtime keeps on its own disk, read back as the model's events: focus
# spans from `operator_attention_spans` in `state/host.db` (replicated between peers) and operator
# chat sends from `user_sends` in `turn-activity.sqlite3`. The host's status summary and the
# hourly attention report read the same two tables through these readers, so both count one way.
# Times are stored as UTC ISO-8601 text with microseconds and a `Z`, which sorts as it compares.
# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import TypeGuard

from base.agents.inbox.attention.model import LOOKBACK, FocusEvent, UserSend
from base.host.boundary.untyped import object_sequence

__all__ = ["read_host_focus_events", "read_host_user_sends"]


def _utc_text(at: datetime) -> str:
    utc = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return utc.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_utc(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _row_tuple(row: object) -> tuple[object, ...]:
    if not _is_row_tuple(row):
        raise TypeError("expected SQLite row tuple")
    return row


def _cell_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string SQLite cell, got {type(value).__name__}")
    return value


def _cell_opt_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int or None SQLite cell, got {type(value).__name__}")
    return value


# meiva:note
# A span that ended after it started is a look at its agent: it opens at `started_at` and the
# client looks away at `ended_at`. A span with no length, or with no agent, is a single focus event.
def read_host_focus_events(
    conn: sqlite3.Connection, *, since: datetime, until: datetime
) -> list[FocusEvent]:
    rows = object_sequence(
        conn.execute(
            """
            SELECT client_id, agent_id, started_at, ended_at
            FROM operator_attention_spans
            WHERE ended_at >= ? AND started_at <= ?
            ORDER BY started_at ASC, span_id ASC
            """,
            (_utc_text(since - LOOKBACK), _utc_text(until)),
        ).fetchall()
    )
    events: list[FocusEvent] = []
    for raw in rows:
        row = _row_tuple(raw)
        client_id = _cell_str(row[0])
        agent_id = _cell_opt_int(row[1])
        started = _parse_utc(_cell_str(row[2]))
        ended = _parse_utc(_cell_str(row[3]))
        if started is None:
            continue
        if ended is not None and ended > started and agent_id is not None:
            events.append(FocusEvent(at=started, client_id=client_id, agent_id=agent_id))
            events.append(FocusEvent(at=ended, client_id=client_id, agent_id=None))
        else:
            events.append(FocusEvent(at=started, client_id=client_id, agent_id=agent_id))
    return events


def read_host_user_sends(
    conn: sqlite3.Connection, *, since: datetime, until: datetime
) -> list[UserSend]:
    rows = object_sequence(
        conn.execute(
            "SELECT sent_at, agent_id FROM user_sends "
            "WHERE sent_at >= ? AND sent_at <= ? ORDER BY sent_at, id",
            (_utc_text(since - LOOKBACK), _utc_text(until)),
        ).fetchall()
    )
    out: list[UserSend] = []
    for raw in rows:
        row = _row_tuple(raw)
        if len(row) < 2:
            continue
        parsed = _parse_utc(_cell_str(row[0]))
        agent_id = _cell_opt_int(row[1])
        if parsed is not None and agent_id is not None:
            out.append(UserSend(at=parsed, agent_id=agent_id))
    return out
