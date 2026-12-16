# meiva:note
# The report round against a home laid out as a host runtime keeps it: focus spans in
# `state/host.db` and operator sends in `turn-activity.sqlite3`. The tables carry only the columns
# the readers select, so these tests pin what the round reads, not the host's full schema.
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from base.agents.inbox.attention.model import QuietHours
from schedules.jobs.attention.attention_report import (
    AttentionData,
    read_host_attention,
    report_round,
)

QUIET = QuietHours(0, 6, "Asia/Shanghai")

NOW = datetime(2026, 12, 4, 16, 30, tzinfo=UTC)


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _host_home(home: Path, *, sends: bool) -> Path:
    state = home / "state"
    state.mkdir(parents=True)
    with closing(sqlite3.connect(state / "host.db")) as conn, conn:
        _ = conn.execute(
            "CREATE TABLE operator_attention_spans (span_id TEXT PRIMARY KEY, client_id TEXT, "
            "agent_id INTEGER, started_at TEXT, ended_at TEXT)"
        )
        for minutes, agent_id in ((30, 7), (29, 8), (28, 7)):
            at = _utc(NOW - timedelta(minutes=minutes))
            _ = conn.execute(
                "INSERT INTO operator_attention_spans VALUES (?, 'tab-report', ?, ?, ?)",
                (f"span-{minutes}", agent_id, at, at),
            )
    if sends:
        with closing(sqlite3.connect(home / "turn-activity.sqlite3")) as conn, conn:
            _ = conn.execute(
                "CREATE TABLE user_sends (id INTEGER PRIMARY KEY, agent_id INTEGER, sent_at TEXT)"
            )
            _ = conn.execute(
                "INSERT INTO user_sends (agent_id, sent_at) VALUES (7, ?)",
                (_utc(NOW - timedelta(minutes=29, seconds=30)),),
            )
    return home


def _reader(home: Path) -> Callable[[datetime, datetime], AttentionData | None]:
    def read(since: datetime, until: datetime) -> AttentionData | None:
        return read_host_attention(home, since=since, until=until)

    return read


def _no_read(_since: datetime, _until: datetime) -> AttentionData | None:
    pytest.fail("no report data should be read")


def test_the_report_goes_to_every_recipient(tmp_path: Path) -> None:
    home = _host_home(tmp_path, sends=True)
    sent: list[tuple[int, str]] = []
    outcome = report_round(
        now=NOW,
        quiet=QUIET,
        recipients=(11, 12),
        read=_reader(home),
        send=lambda agent_id, text: sent.append((agent_id, text)),
    )
    assert [agent_id for agent_id, _ in sent] == [11, 12]
    assert "Attention report, 2026-12-05 00:30 (Asia/Shanghai)" in sent[0][1]
    assert "Today so far: 2 switches" in sent[0][1]
    assert outcome == "attention report sent to 11, 12"


def test_the_sends_are_read_from_the_turn_activity_log(tmp_path: Path) -> None:
    home = _host_home(tmp_path, sends=True)
    data = read_host_attention(home, since=NOW - timedelta(hours=1), until=NOW)
    assert data is not None
    events, sends = data
    assert [event.agent_id for event in events] == [7, 8, 7]
    assert [send.agent_id for send in sends] == [7]


def test_a_host_without_a_send_log_reports_its_focus(tmp_path: Path) -> None:
    home = _host_home(tmp_path, sends=False)
    sent: list[str] = []
    outcome = report_round(
        now=NOW,
        quiet=QUIET,
        recipients=(11,),
        read=_reader(home),
        send=lambda _agent_id, text: sent.append(text),
    )
    assert outcome == "attention report sent to 11"
    assert "Today so far: 2 switches" in sent[0]


def test_a_home_without_a_host_database_sends_nothing(tmp_path: Path) -> None:
    outcome = report_round(
        now=NOW,
        quiet=QUIET,
        recipients=(11,),
        read=_reader(tmp_path),
        send=lambda _agent_id, _text: pytest.fail("nothing should be sent"),
    )
    assert "no host attention database" in outcome


def test_no_recipients_sends_nothing() -> None:
    outcome = report_round(
        now=NOW,
        quiet=QUIET,
        recipients=(),
        read=_no_read,
        send=lambda _agent_id, _text: pytest.fail("nothing should be sent"),
    )
    assert "no report recipients configured" in outcome


def test_unset_timezone_skips_reporting() -> None:
    outcome = report_round(
        now=NOW,
        quiet=QuietHours(0, 6, None),
        recipients=(11,),
        read=_no_read,
        send=lambda _agent_id, _text: pytest.fail("nothing should be sent"),
    )
    assert "no time zone configured" in outcome


def test_an_inactive_hour_sends_nothing(tmp_path: Path) -> None:
    home = _host_home(tmp_path, sends=True)
    outcome = report_round(
        now=datetime.fromisoformat("2001-01-01T10:00:00+00:00"),
        quiet=QUIET,
        recipients=(11,),
        read=_reader(home),
        send=lambda _agent_id, _text: pytest.fail("nothing should be sent"),
    )
    assert "no attention activity" in outcome


def test_an_unreachable_recipient_fails_the_round_after_the_others(tmp_path: Path) -> None:
    home = _host_home(tmp_path, sends=True)
    delivered: list[int] = []

    def send(agent_id: int, _text: str) -> None:
        if agent_id == 11:
            raise ConnectionError("gateway refused")
        delivered.append(agent_id)

    with pytest.raises(RuntimeError, match="an agent: gateway refused"):
        report_round(
            now=NOW,
            quiet=QUIET,
            recipients=(11, 12),
            read=_reader(home),
            send=send,
        )
    assert delivered == [12]
