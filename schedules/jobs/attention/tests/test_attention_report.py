from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from base.agents.inbox.attention.model import AttentionPolicy, QuietHours
from base.db.tests.identity_rows import create_agent
from schedules.jobs.attention.attention_report import report_round

POLICY = AttentionPolicy(
    reminders_enabled=True,
    quiet=QuietHours(0, 6, "Asia/Shanghai"),
    max_switches_5h=60,
    max_switches_week=600,
)


def _connect(db_url: str) -> Callable[[], AbstractContextManager[psycopg.Connection]]:
    return lambda: psycopg.connect(db_url)


NOW = datetime(2026, 12, 4, 16, 30, tzinfo=UTC)


def _active_hour(conn: psycopg.Connection) -> datetime:
    first, second = create_agent(conn), create_agent(conn)
    now = NOW
    for minutes, agent_id in ((30, first), (29, second), (28, first)):
        conn.execute(
            "INSERT INTO user_attention_events (client_id, agent_id, recorded_at) "
            "VALUES ('tab-report', %s, %s)",
            (agent_id, now - timedelta(minutes=minutes)),
        )
    conn.commit()
    return now


def test_the_report_goes_to_every_recipient(db_conn: psycopg.Connection, db_url: str) -> None:
    now = _active_hour(db_conn)
    sent: list[tuple[int, str]] = []
    outcome = report_round(
        now=now,
        policy=POLICY,
        recipients=(11, 12),
        connect=_connect(db_url),
        send=lambda agent_id, text: sent.append((agent_id, text)),
    )
    assert [agent_id for agent_id, _ in sent] == [11, 12]
    assert "Attention report, 2026-12-05 00:30 (Asia/Shanghai)" in sent[0][1]
    assert "Today so far: 2 switches" in sent[0][1]
    assert "switches" in sent[0][1]
    assert outcome == "attention report sent to 11, 12"


def test_no_recipients_sends_nothing(db_url: str) -> None:
    outcome = report_round(
        now=datetime.fromisoformat("2026-12-04T10:00:00+00:00"),
        policy=POLICY,
        recipients=(),
        connect=_connect(db_url),
        send=lambda _agent_id, _text: pytest.fail("nothing should be sent"),
    )
    assert "no report recipients configured" in outcome


def test_unset_timezone_skips_reporting() -> None:
    outcome = report_round(
        now=NOW,
        policy=replace(POLICY, quiet=QuietHours(0, 6, None)),
        recipients=(11,),
        connect=lambda: pytest.fail("no report data should be read"),
        send=lambda _agent_id, _text: pytest.fail("nothing should be sent"),
    )
    assert "no time zone configured" in outcome


def test_an_inactive_hour_sends_nothing(db_url: str) -> None:
    outcome = report_round(
        now=datetime.fromisoformat("2001-01-01T10:00:00+00:00"),
        policy=POLICY,
        recipients=(11,),
        connect=_connect(db_url),
        send=lambda _agent_id, _text: pytest.fail("nothing should be sent"),
    )
    assert "no attention activity" in outcome


def test_an_unreachable_recipient_fails_the_round_after_the_others(
    db_conn: psycopg.Connection, db_url: str
) -> None:
    now = _active_hour(db_conn)
    delivered: list[int] = []

    def send(agent_id: int, _text: str) -> None:
        if agent_id == 11:
            raise ConnectionError("gateway refused")
        delivered.append(agent_id)

    with pytest.raises(RuntimeError, match="agent 11: gateway refused"):
        report_round(
            now=now,
            policy=POLICY,
            recipients=(11, 12),
            connect=_connect(db_url),
            send=send,
        )
    assert delivered == [12]
