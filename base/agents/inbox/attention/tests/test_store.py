from __future__ import annotations

from datetime import datetime, timedelta

import psycopg
import pytest

from base.agents.inbox.attention.model import AttentionPolicy, QuietHours
from base.agents.inbox.attention.store import (
    REMINDER_SOURCE,
    read_focus_events,
    read_user_sends,
    record_focus,
    remind_if_due,
)
from base.agents.messages.kwargs import NoteTag
from base.db import create_agent


def _now(conn: psycopg.Connection) -> datetime:
    row = conn.execute("SELECT now()").fetchone()
    assert row is not None
    value = row[0]
    assert isinstance(value, datetime)
    return value


def _policy(*, enabled: bool = True, max_5h: int = 3) -> AttentionPolicy:
    return AttentionPolicy(
        reminders_enabled=enabled,
        quiet=QuietHours(0, 0, "UTC"),
        max_switches_5h=max_5h,
        max_switches_week=1000,
    )


def _hop(conn: psycopg.Connection, now: datetime, agents: list[int], times: int) -> None:
    for i in range(times + 1):
        conn.execute(
            "INSERT INTO user_attention_events (client_id, agent_id, recorded_at) VALUES (%s, %s, %s)",
            ("tab", agents[i % len(agents)], now - timedelta(minutes=times + 1 - i)),
        )


def test_focus_rows_round_trip(db_conn: psycopg.Connection) -> None:
    agent_id = create_agent(db_conn)
    record_focus(db_conn, client_id="tab-1", agent_id=agent_id)
    record_focus(db_conn, client_id="tab-1", agent_id=None)
    db_conn.commit()
    now = _now(db_conn)
    events = read_focus_events(db_conn, since=now - timedelta(minutes=1), until=now)
    assert [(e.client_id, e.agent_id) for e in events][-2:] == [
        ("tab-1", agent_id),
        ("tab-1", None),
    ]


def test_a_blank_client_id_is_refused_by_the_table(db_conn: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        record_focus(db_conn, client_id="", agent_id=None)
    db_conn.rollback()


def test_user_sends_are_the_users_own_chats(db_conn: psycopg.Connection) -> None:
    agent_id = create_agent(db_conn)
    db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source) VALUES "
        "(%s, 'hi', 'chat', 'user'), (%s, 'peer', 'chat', 'agent:1')",
        (agent_id, agent_id),
    )
    db_conn.commit()
    now = _now(db_conn)
    sends = read_user_sends(db_conn, since=now - timedelta(minutes=1), until=now)
    assert [s.agent_id for s in sends if s.agent_id == agent_id] == [agent_id]


def test_a_reminder_is_written_once_per_crossing(db_conn: psycopg.Connection) -> None:
    first, second, target = create_agent(db_conn), create_agent(db_conn), create_agent(db_conn)
    now = _now(db_conn)
    _hop(db_conn, now, [first, second], times=6)
    db_conn.commit()

    inbound_id = remind_if_due(db_conn, agent_id=target, now=now, policy=_policy())
    db_conn.commit()
    assert inbound_id is not None
    row = db_conn.execute(
        "SELECT kind, source, payload, content FROM inbound_messages WHERE id = %s", (inbound_id,)
    ).fetchone()
    assert row is not None
    kind, source, payload, content = row
    assert (kind, source) == ("system_note", REMINDER_SOURCE)
    assert payload["note_tag"] == NoteTag.ATTENTION.value
    assert payload["attention_reasons"] == ["switches_5h"]
    assert "6 times in the last 5 hours" in content

    assert remind_if_due(db_conn, agent_id=target, now=now, policy=_policy()) is None
    assert remind_if_due(db_conn, agent_id=first, now=now, policy=_policy()) is not None
    db_conn.rollback()


def test_no_reminder_within_quota_or_when_switched_off(db_conn: psycopg.Connection) -> None:
    first, second = create_agent(db_conn), create_agent(db_conn)
    now = _now(db_conn)
    _hop(db_conn, now, [first, second], times=6)
    db_conn.commit()
    assert remind_if_due(db_conn, agent_id=first, now=now, policy=_policy(max_5h=50)) is None
    assert remind_if_due(db_conn, agent_id=first, now=now, policy=_policy(enabled=False)) is None
    db_conn.rollback()
