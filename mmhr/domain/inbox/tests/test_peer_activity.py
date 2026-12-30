from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shlex import quote
from sqlite3 import Connection
from uuid import UUID

import pytest

from mmhr.domain.inbox.fleet_activity import read_local_fleet_activity
from mmhr.storage.schemas.agent import AGENT_DB

_AGENT = UUID("0198c1a0-0000-7000-8000-000000000301")
_SENDER = UUID("0198c1a0-0000-7000-8000-000000000302")
_START = datetime(2026, 12, 26, 1, tzinfo=UTC)
_END = _START + timedelta(seconds=2)
_PRIVATE_BODY = "private text and shell parameters"


def _input(conn: Connection, kind: str, key: str, offset: float, ordinal: int) -> None:
    principal = f"agent:{_SENDER}" if kind == "peer" else "user:fixture"
    _ = conn.execute(
        "INSERT INTO host_inbox VALUES (?, ?, ?, ?, 'digest', ?, ?, NULL, 'steer', ?)",
        (
            ordinal + 1,
            key,
            principal,
            key,
            kind,
            _PRIVATE_BODY,
            (_START + timedelta(seconds=offset)).isoformat(),
        ),
    )
    _ = conn.execute(
        "INSERT INTO host_projected_turn_inputs VALUES (?, 'fixture-turn', ?)",
        (ordinal + 1, ordinal),
    )


@pytest.mark.parametrize(
    ("key", "extra", "expected"),
    [
        ("coordination", None, "pure_peer"),
        ("coordination", ("user", 0.2), "user_at_start"),
        ("coordination", ("question_answer", 1.5), "user_steer"),
        ("coordination", ("schedule", 1.5), "other_mixed"),
        ("birth-prompt:fixture", None, "birth"),
        ("peer-interrupt:fixture", None, "interrupt"),
        ("probe-fixture", None, "probe"),
    ],
)
def test_peer_cohorts_and_redaction(
    tmp_path: Path, key: str, extra: tuple[str, float] | None, expected: str
) -> None:
    db = tmp_path / str(_AGENT) / "agent.db"
    db.parent.mkdir()
    AGENT_DB.ensure(db, darwin=False, timeout_s=2)
    with AGENT_DB.write(db, darwin=False, timeout_s=2) as conn:
        _ = conn.execute(
            "INSERT INTO host_projected_turns VALUES "
            "('fixture-turn', 'input', 'completed', '{}', NULL, NULL, NULL, ?, ?, 1)",
            (_START.isoformat(), _END.isoformat()),
        )
        _input(conn, "peer", key, 0, 0)
        if extra is not None:
            _input(conn, extra[0], "extra-input", extra[1], 1)
        _ = conn.execute(
            "INSERT INTO timeline_items (rev, item_id, turn_id, kind, status, payload) "
            "VALUES (1, 'reply', 'fixture-turn', 'assistant_message', 'completed', ?)",
            (f"MEIVA_HIDE_FROM_USER\n{_PRIVATE_BODY}",),
        )
    ordinary = read_local_fleet_activity(tmp_path, observed_at=_END)
    assert ordinary.peer_activity is None
    scanned = read_local_fleet_activity(tmp_path, observed_at=_END, include_peer_activity=True)
    facts = scanned.peer_activity
    assert facts is not None
    (agent,) = facts.agents
    (turn,) = agent.turns
    assert turn.kind == expected
    assert turn.action == "idle"
    assert _PRIVATE_BODY not in facts.model_dump_json()
    assert key not in facts.model_dump_json()


def _turn(
    conn: Connection, key: str, start: datetime, end: datetime, *, origin: str = "input"
) -> None:
    _ = conn.execute(
        "INSERT INTO host_projected_turns VALUES "
        '(?, ?, \'completed\', \'{"harness":"codex","session_id":"session"}\', '
        "NULL, NULL, NULL, ?, ?, 1)",
        (key, origin, start.isoformat(), end.isoformat()),
    )


def _tool(
    conn: Connection,
    name: str,
    args: str,
    at: datetime,
    *,
    key: str = "fixture-turn",
    item: str = "call",
    status: str = "completed",
) -> None:
    _ = conn.execute(
        "INSERT INTO timeline_items "
        "(rev, item_id, turn_id, kind, status, source, payload, started_at) "
        "VALUES (1, ?, ?, 'tool_call', 'completed', ?, ?, ?)",
        (item, key, name, args, at.isoformat()),
    )
    _ = conn.execute(
        "INSERT INTO timeline_items "
        "(rev, item_id, turn_id, parent_item_id, kind, status, payload) "
        "VALUES (1, ?, ?, ?, 'tool_call_output', ?, '')",
        (f"{item}-result", key, item, status),
    )


@pytest.mark.parametrize(
    ("name", "args", "status", "expected"),
    [
        ("Bash", '{"command":"git status --short"}', "completed", "idle"),
        (
            "command",
            '["/bin/zsh","-lc","cd /tmp && git status && gh pr checks"]',
            "completed",
            "idle",
        ),
        ("list_dir", "{}", "completed", "idle"),
        ("meiva.ui.set_steps", "{}", "completed", "idle"),
        ("grep_search", "{}", "completed", "substantive"),
        ("command", "cd /tmp && git diff | head -20", "completed", "substantive"),
        ("command", "tail -40 service.log", "completed", "idle"),
        ("command", "gh pr checks | jq '.[]'", "completed", "idle"),
        ("command", "sqlite3 -readonly state.db 'select id from item'", "completed", "substantive"),
        ("command", "python -c 'import meiva; meiva.agents.list_agents()'", "completed", "idle"),
        ("command", "cqlsh --diagnose", "completed", "substantive"),
        (
            "Bash",
            '{"command":"git merge-tree --write-tree HEAD main >/tmp/fixture"}',
            "completed",
            "substantive",
        ),
        ("Bash", '{"command":"git commit -m fixture"}', "failed", "uncertain"),
        ("Bash", '{"command":"echo meiva.agents.spawn"}', "completed", "idle"),
        ("Bash", '{"command":"git commit -m fixture"}', "completed", "effective"),
        ("meiva.agents.spawn", "{}", "completed", "effective"),
        ("meiva.ui.ask", "{}", "completed", "effective"),
        ("apply_patch", _PRIVATE_BODY, "completed", "effective"),
    ],
)
def test_activity_evidence_uses_results(
    tmp_path: Path, name: str, args: str, status: str, expected: str
) -> None:
    db = tmp_path / str(_AGENT) / "agent.db"
    db.parent.mkdir()
    AGENT_DB.ensure(db, darwin=False, timeout_s=2)
    with AGENT_DB.write(db, darwin=False, timeout_s=2) as conn:
        _turn(conn, "fixture-turn", _START, _END)
        _input(conn, "peer", "coordination", 0, 0)
        _tool(conn, name, args, _START + timedelta(seconds=1), status=status)
    result = read_local_fleet_activity(tmp_path, observed_at=_END, include_peer_activity=True)
    assert result.peer_activity is not None
    assert result.peer_activity.agents[0].turns[0].action == expected
    assert _PRIVATE_BODY not in result.peer_activity.model_dump_json()


def test_send_key_survives_long_command_and_followup_excludes_second_send(tmp_path: Path) -> None:
    db = tmp_path / str(_AGENT) / "agent.db"
    db.parent.mkdir()
    AGENT_DB.ensure(db, darwin=False, timeout_s=2)
    followup = _END + timedelta(seconds=8)
    long_send = (
        "python - <<'PY'\n"
        f"meiva.agents.send_message('{_SENDER}', '{_PRIVATE_BODY * 200}', operation_key='same-key')\n"
        "PY"
    )
    with AGENT_DB.write(db, darwin=False, timeout_s=2) as conn:
        _turn(conn, "fixture-turn", _START, _END)
        _input(conn, "peer", "coordination", 0, 0)
        _tool(conn, "Bash", "git commit -m fixture", _START, status="failed")
        _tool(conn, "Bash", long_send, _END, item="send")
        _turn(conn, "follow-up", followup, followup, origin="harness")
        _tool(conn, "Read", "{}", followup, key="follow-up", item="read")
    result = read_local_fleet_activity(tmp_path, observed_at=followup, include_peer_activity=True)
    assert result.peer_activity is not None
    (agent,) = result.peer_activity.agents
    first, _ = agent.turns
    (send,) = agent.sends
    assert first.action == "effective"
    assert first.last_work_at is None
    assert first.followup_work_at == followup
    assert send.recipient == _SENDER
    assert send.operation is not None
    assert "same-key" not in result.peer_activity.model_dump_json()
    assert _PRIVATE_BODY not in result.peer_activity.model_dump_json()


def test_usage_attribution_preserves_late_exact_and_ambiguous_session_rows(tmp_path: Path) -> None:
    db = tmp_path / str(_AGENT) / "agent.db"
    db.parent.mkdir()
    AGENT_DB.ensure(db, darwin=False, timeout_s=2)
    overlapping = _START + timedelta(seconds=1)
    late = _END + timedelta(seconds=20)
    with AGENT_DB.write(db, darwin=False, timeout_s=2) as conn:
        _turn(conn, "fixture-turn", _START, _END)
        _input(conn, "peer", "coordination", 0, 0)
        _turn(conn, "overlap", overlapping, _END, origin="harness")
        _ = conn.executemany(
            "INSERT INTO host_llm_usage_ledger VALUES (?, ?, ?, 'api', 'fixture', 1, 10, 2, "
            "0, 3, 4, 0, 0, ?, ?)",
            [
                ("exact-late", 1, late.isoformat(), 0.1, 1),
                ("codex:session:overlap", 0, overlapping.isoformat(), 0.2, 1),
                ("codex:session:unique", 0, _START.isoformat(), None, 0),
            ],
        )
    result = read_local_fleet_activity(tmp_path, observed_at=late, include_peer_activity=True)
    assert result.peer_activity is not None
    usage = result.peer_activity.agents[0].usage
    assert (usage.total.rows, usage.total.priced, usage.total.cache_write) == (3, 2, 12)
    assert (usage.exact.rows, usage.estimated.rows) == (1, 1)
    assert usage.idle_exact.cost_usd == 0.1
    assert usage.idle_estimated.rows == 1
    assert usage.idle_turns_with_usage == 1


def test_owner_exclusion_keeps_ordinary_metrics(tmp_path: Path) -> None:
    db = tmp_path / str(_AGENT) / "agent.db"
    db.parent.mkdir()
    AGENT_DB.ensure(db, darwin=False, timeout_s=2)
    with AGENT_DB.write(db, darwin=False, timeout_s=2) as conn:
        _turn(conn, "fixture-turn", _START, _END)
        _input(conn, "peer", "coordination", 0, 0)
    result = read_local_fleet_activity(
        tmp_path,
        observed_at=_END,
        include_peer_activity=True,
        peer_exclude_agent=1289,
        alias_for=lambda agent: 1289 if agent == _SENDER else None,
    )
    assert result.peer_activity is not None
    assert result.peer_activity.agents == ()
    assert result.metrics.turns == 1


def test_nested_shell_preserves_each_literal_sdk_send(tmp_path: Path) -> None:
    db = tmp_path / str(_AGENT) / "agent.db"
    db.parent.mkdir()
    AGENT_DB.ensure(db, darwin=False, timeout_s=2)
    code = (
        "from meiva.agents import send_message as send\n"
        "target = 101\nkey = 'first-send'\n"
        f"send(agent_id=target, content={_PRIVATE_BODY!r}, operation_key=key)\n"
        f"send('{_SENDER}', {_PRIVATE_BODY!r}, operation_key='second-send')"
    )
    inner = f"uv run python -u -c{quote(code)}"
    args = json.dumps({"argv": ["/bin/zsh", "-lc", inner]})
    with AGENT_DB.write(db, darwin=False, timeout_s=2) as conn:
        _turn(conn, "fixture-turn", _START, _END)
        _input(conn, "peer", "coordination", 0, 0)
        _tool(conn, "command", args, _START)
        _ = conn.execute(
            "UPDATE timeline_items SET created_at = ? WHERE kind = 'tool_call_output'",
            (_END.isoformat(),),
        )
    result = read_local_fleet_activity(tmp_path, observed_at=_END, include_peer_activity=True)
    assert result.peer_activity is not None
    (agent,) = result.peer_activity.agents
    assert [send.recipient for send in agent.sends] == [101, _SENDER]
    assert all(send.ended_at == _END for send in agent.sends)
    assert len({send.operation for send in agent.sends}) == 2
    assert "first-send" not in result.peer_activity.model_dump_json()


def test_peer_tail_adds_clock_slack_to_database_mtime_cutoff(tmp_path: Path) -> None:
    db = tmp_path / str(_AGENT) / "agent.db"
    db.parent.mkdir()
    AGENT_DB.ensure(db, darwin=False, timeout_s=2)
    with AGENT_DB.write(db, darwin=False, timeout_s=2) as conn:
        _turn(conn, "fixture-turn", _START, _END)
        _input(conn, "peer", "coordination", 0, 0)
    since = _START + timedelta(seconds=59)
    mtime = (_START - timedelta(seconds=1, milliseconds=1)).timestamp()
    os.utime(db, (mtime, mtime))
    newer = read_local_fleet_activity(
        tmp_path,
        since=since,
        observed_at=since + timedelta(minutes=2),
        include_peer_activity=True,
    )
    assert newer.peer_activity is not None
    assert newer.peer_activity.agents[0].receipts[0].received_at == _START
    assert newer.metrics.turns == 0
