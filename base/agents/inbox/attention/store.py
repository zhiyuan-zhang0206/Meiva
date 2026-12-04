# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

import psycopg

from base.agents.inbox.attention.model import (
    LOOKBACK,
    WEEK,
    AttentionPolicy,
    AttentionReason,
    FocusEvent,
    PriorReminder,
    UserSend,
    quota_state,
    reasons_to_remind,
)
from base.agents.inbox.attention.texts import reminder_note
from base.agents.inbox.insert import insert_inbound_message_in_transaction
from base.agents.messages.inbound import InboundKind
from base.agents.messages.kwargs import NoteTag
from base.db.rows import query_all

__all__ = [
    "REMINDER_SOURCE",
    "read_focus_events",
    "read_user_sends",
    "record_focus",
    "remind_if_due",
]

REMINDER_SOURCE = "system:attention"
_REASONS_KEY = "attention_reasons"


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


@dataclass(frozen=True, slots=True)
class _ReminderRow:
    created_at: datetime
    reasons: list[str]


def _prior_reminders(
    conn: psycopg.Connection, *, agent_id: int, since: datetime
) -> list[PriorReminder]:
    rows = query_all(
        conn,
        _ReminderRow,
        "SELECT created_at, ARRAY(SELECT jsonb_array_elements_text(payload -> %s)) AS reasons "
        "FROM inbound_messages WHERE agent_id = %s AND kind = 'system_note' AND source = %s "
        "AND created_at >= %s",
        (_REASONS_KEY, agent_id, REMINDER_SOURCE, since),
    )
    return [
        PriorReminder(row.created_at, frozenset(AttentionReason(r) for r in row.reasons))
        for row in rows
    ]


def remind_if_due(
    conn: psycopg.Connection, *, agent_id: int, now: datetime, policy: AttentionPolicy
) -> int | None:
    if not policy.reminders_enabled:
        return None
    state = quota_state(
        read_focus_events(conn, since=now - WEEK, until=now), now=now, policy=policy
    )
    if not state.reasons:
        return None
    prior = _prior_reminders(conn, agent_id=agent_id, since=now - WEEK)
    reasons = reasons_to_remind(state, prior, policy=policy)
    if not reasons:
        return None
    with conn.cursor() as cur:
        inbound_id, _event = insert_inbound_message_in_transaction(
            cur,
            agent_id,
            reminder_note(replace(state, reasons=reasons), policy),
            REMINDER_SOURCE,
            kind=InboundKind.SYSTEM_NOTE.value,
            created_at=now,
            payload={
                "note_tag": NoteTag.ATTENTION.value,
                _REASONS_KEY: [reason.value for reason in reasons],
            },
        )
    return inbound_id
