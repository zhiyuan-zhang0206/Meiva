# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import psycopg

from base.agents.inbox.attention.model import LOOKBACK, FocusEvent, UserSend
from base.db.rows import query_all

__all__ = ["read_focus_events", "read_user_sends", "record_focus"]


def record_focus(
    conn: psycopg.Connection, *, client_id: str, agent_id: int | None, at: datetime
) -> None:
    with conn.cursor() as cur:
        _ = cur.execute(
            "INSERT INTO user_attention_events (client_id, agent_id, recorded_at) VALUES (%s, %s, %s)",
            (client_id, agent_id, at),
        )


@dataclass(frozen=True, slots=True)
class _FocusRow:
    recorded_at: datetime
    client_id: str
    agent_id: int | None


def read_focus_events(
    conn: psycopg.Connection, *, since: datetime, until: datetime
) -> list[FocusEvent]:
    rows = query_all(
        conn,
        _FocusRow,
        "SELECT recorded_at, client_id, agent_id FROM user_attention_events "
        "WHERE recorded_at >= %s AND recorded_at <= %s ORDER BY recorded_at, id",
        (since - LOOKBACK, until),
    )
    return [FocusEvent(row.recorded_at, row.client_id, row.agent_id) for row in rows]


@dataclass(frozen=True, slots=True)
class _SendRow:
    created_at: datetime
    agent_id: int


def read_user_sends(
    conn: psycopg.Connection, *, since: datetime, until: datetime
) -> list[UserSend]:
    rows = query_all(
        conn,
        _SendRow,
        "SELECT created_at, agent_id FROM inbound_messages "
        "WHERE kind = 'chat' AND source = 'user' AND created_at >= %s AND created_at <= %s "
        "ORDER BY created_at, id",
        (since - LOOKBACK, until),
    )
    return [UserSend(row.created_at, row.agent_id) for row in rows]
