from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from base.agents.inbox.attention.store import read_focus_events, read_user_sends, record_focus
from base.db.tests.identity_rows import create_agent

NOW = datetime(2026, 12, 4, 16, 30, tzinfo=UTC)


def test_focus_rows_round_trip(db_conn: psycopg.Connection) -> None:
    agent_id = create_agent(db_conn)
    record_focus(db_conn, client_id="tab-1", agent_id=agent_id, at=NOW)
    record_focus(db_conn, client_id="tab-1", agent_id=None, at=NOW)
    db_conn.commit()
    now = NOW
    events = read_focus_events(db_conn, since=now - timedelta(minutes=1), until=now)
    assert [(e.client_id, e.agent_id) for e in events][-2:] == [
        ("tab-1", agent_id),
        ("tab-1", None),
    ]


def test_a_blank_client_id_is_refused_by_the_table(db_conn: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        record_focus(db_conn, client_id="", agent_id=None, at=NOW)
    db_conn.rollback()


def test_user_sends_are_the_users_own_chats(db_conn: psycopg.Connection) -> None:
    agent_id = create_agent(db_conn)
    db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, created_at) VALUES "
        "(%s, 'hi', 'chat', 'user', %s), (%s, 'peer', 'chat', 'agent:1', %s)",
        (agent_id, NOW, agent_id, NOW),
    )
    db_conn.commit()
    now = NOW
    sends = read_user_sends(db_conn, since=now - timedelta(minutes=1), until=now)
    assert [s.agent_id for s in sends if s.agent_id == agent_id] == [agent_id]
