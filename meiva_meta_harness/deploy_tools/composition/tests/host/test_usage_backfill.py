import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import LiteralString
from uuid import UUID

import pytest

from base.host.boundary.untyped import object_sequence
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.pricing.archive import load_price_book
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.provider.recorded_calls import RecordedCall
from meiva_meta_harness.agent_host.invocation.provider.usage_record import price_recorded_call
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import (
    iso_utc,
    upsert_usage_rows,
)
from meiva_meta_harness.deploy_tools.usage_backfill import UsageRepair, open_repair
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER

_NOW = datetime(2026, 12, 23, tzinfo=UTC)
_HOSTED = datetime(2026, 12, 20, tzinfo=UTC)
_POSTGRES = datetime(2026, 12, 10, tzinfo=UTC)
_FIRST = UUID("0190a000-0000-7000-8000-00000000000a")
_SECOND = UUID("0190a000-0000-7000-8000-00000000000b")
_SESSIONS = {
    _FIRST: "0190a000-0000-7000-8000-000000000001",
    _SECOND: "0190a000-0000-7000-8000-000000000002",
}
_PRICED, _UNKNOWN = "claude-sonnet-5-5", "model-nobody-priced"


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _record(path: Path, session: str, calls: Iterable[tuple[str, int, datetime]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = (
        {
            "type": "assistant",
            "sessionId": session,
            "timestamp": at.isoformat(),
            "message": {
                "id": message_id,
                "model": _UNKNOWN if "unknown" in message_id else _PRICED,
                "usage": {"input_tokens": 10, "output_tokens": tokens_out},
            },
        }
        for message_id, tokens_out, at in calls
    )
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _host(home: Path) -> HostLocalWrites:
    state = home / "state"
    node = HostLocalNode(
        state / "agents",
        state / "host.db",
        CLUSTER,
        frozenset({"mini"}),
        "mini",
        False,
        2,
        nullcontext(),
    )
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    for agent, session in _SESSIONS.items():
        (state / "agents" / str(agent)).mkdir(parents=True)
        writes.activate(agent)
        record_local(node.host_db, node.local_node, agent)
        with writes.local_turn_transaction(agent, write=True) as (conn, _):
            # All that names a session as the Agent's own.
            _ = conn.execute(
                "INSERT INTO host_projected_turns "
                "(turn_key, origin, status, started_at, result_json, projection_version) "
                "VALUES (?, 'harness', 'completed', ?, ?, 1)",
                (
                    f"turn:{session}",
                    _HOSTED.isoformat(),
                    json.dumps({"harness": "claude_code", "session_id": session}),
                ),
            )
    return writes


def _book(
    writes: HostLocalWrites, agent: UUID, session: str, message: str, model: str = _PRICED
) -> None:
    call = RecordedCall(
        harness="claude_code",
        call_id=f"claude:{session}:{message}",
        occurred_at=_HOSTED,
        model=model,
        tokens_in=10,
        tokens_out=5,
    )
    row = price_recorded_call(call, fallback_model=None, now=_NOW, prices=load_price_book())
    with writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = upsert_usage_rows(conn, (row,))


_ALL: LiteralString = "SELECT * FROM host_llm_usage_ledger ORDER BY call_id"
_CALLS: LiteralString = (
    "SELECT substr(call_id, 45), tokens_out FROM host_llm_usage_ledger ORDER BY call_id"
)
_TIMES: LiteralString = "SELECT occurred_at FROM host_llm_usage_ledger"
_COSTS: LiteralString = "SELECT cost_usd, priced FROM host_llm_usage_ledger ORDER BY call_id"


def _rows(writes: HostLocalWrites, agent: UUID, sql: LiteralString = _ALL) -> list[object]:
    with writes.local_turn_transaction(agent, write=False) as (conn, _):
        return list(object_sequence(conn.execute(sql).fetchall()))


def _repair(tmp_path: Path) -> UsageRepair:
    return open_repair(tmp_path / "host", tmp_path, _NOW)


def _ledger(writes: HostLocalWrites, agent: UUID | str) -> Path:
    return writes.node.agent_state_dir / str(agent) / "agent.db"


def _undo(tmp_path: Path, writes: HostLocalWrites, switch: str) -> None:
    for script in (tmp_path / "host" / "backups" / "usage-ledger").glob(f"*-{switch}/*/undo.sql"):
        assert script.stat().st_mode & 0o077 == 0
        with closing(sqlite3.connect(_ledger(writes, script.parent.name))) as conn:
            _ = conn.executescript(script.read_text(encoding="utf-8"))
            restored = object_sequence(conn.execute(_ALL).fetchall())
        with closing(sqlite3.connect(script.parent / "agent.db")) as conn:
            assert object_sequence(conn.execute(_ALL).fetchall()) == restored


def _host_with_missing_calls(tmp_path: Path) -> HostLocalWrites:
    writes = _host(tmp_path / "host")
    _book(writes, _FIRST, _SESSIONS[_FIRST], "msg_booked")
    main = project_record_path(tmp_path / ".claude", Path("/work"), _SESSIONS[_FIRST])
    _record(
        main,
        _SESSIONS[_FIRST],
        [
            ("msg_postgres_counted", 5, _POSTGRES),
            ("msg_booked", 90, _HOSTED),
            ("msg_missing", 6, _HOSTED),
        ],
    )
    _record(
        main.with_suffix("") / "subagents" / "agent-a1.jsonl",
        _SESSIONS[_FIRST],
        [("msg_unknown", 7, _HOSTED)],
    )
    # The second Agent's session is a fork of the first one's.
    _record(
        project_record_path(tmp_path / ".claude", Path("/work"), _SESSIONS[_SECOND]),
        _SESSIONS[_SECOND],
        [("msg_missing", 6, _HOSTED), ("msg_own", 8, _HOSTED)],
    )
    return writes


def test_without_a_switch_missing_calls_are_only_reported(tmp_path: Path) -> None:
    writes = _host_with_missing_calls(tmp_path)
    before = {agent: _rows(writes, agent) for agent in _SESSIONS}

    dry = _repair(tmp_path).missing(write=False)
    assert (dry["agents"], dry["corrected_calls"], dry["written"]) == (2, 1, 0)
    assert isinstance(found := dry["by_cli"], dict)
    assert (found["claude"]["calls"], found["claude"]["tokens_out"]) == (3, 6 + 7 + 8)
    assert found["claude"]["no_price"] == {_UNKNOWN: {"calls": 1, "tokens_in": 10, "tokens_out": 7}}
    assert {agent: _rows(writes, agent) for agent in _SESSIONS} == before
    assert not (tmp_path / "host" / "backups").exists()


def test_missing_calls_are_added_once_at_their_own_time(tmp_path: Path) -> None:
    writes = _host_with_missing_calls(tmp_path)
    before = {agent: _rows(writes, agent) for agent in _SESSIONS}

    assert _repair(tmp_path).missing(write=True)["written"] == 4
    assert _rows(writes, _FIRST, _CALLS) == [
        ("msg_booked", 90),
        ("msg_missing", 6),
        ("msg_unknown", 7),
    ]
    assert _rows(writes, _SECOND, _CALLS) == [("msg_own", 8)]
    # The usage charts read this time: nothing lands on the day of the repair.
    times = [row for agent in _SESSIONS for row in _rows(writes, agent, _TIMES)]
    assert set(times) == {(iso_utc(_HOSTED),)}

    again = _repair(tmp_path).missing(write=True)
    assert (again["agents"], again["corrected_calls"], again["written"]) == (0, 0, 0)
    _undo(tmp_path, writes, "add-missing")
    assert {agent: _rows(writes, agent) for agent in _SESSIONS} == before


def test_rows_that_are_no_cli_call_are_counted_and_left_alone(tmp_path: Path) -> None:
    writes = _host_with_missing_calls(tmp_path)
    # The Host's own model calls have ids without a colon; the others are forms nobody writes yet.
    others = ("0190a0000000700080000000000000ff", "claude:msg_short", "new:a:b:c", "")
    call = RecordedCall("claude_code", "", _HOSTED, _PRICED, tokens_in=10, tokens_out=5)
    row = price_recorded_call(call, fallback_model=None, now=_NOW, prices=load_price_book())
    for agent in _SESSIONS:
        with writes.local_turn_transaction(agent, write=True) as (conn, _):
            _ = upsert_usage_rows(conn, [replace(row, call_id=call_id) for call_id in others])
    before = {agent: set(_rows(writes, agent)) for agent in _SESSIONS}

    report = _repair(tmp_path).run(["add-missing"], free_bytes=1 << 40)

    match report:
        case {"drop-duplicates": {"rows": 0}, "add-missing": {"written": 4}}:
            assert report["skipped_rows"] == {"claude:": 2, "new:": 2, "no prefix": 4}
        case _:
            pytest.fail(f"Unexpected report: {report}")
    own = {agent: before[agent] - set(_rows(writes, agent)) for agent in _SESSIONS}
    # Only the row whose record has the whole reply changed.
    assert [len(own[agent]) for agent in (_FIRST, _SECOND)] == [1, 0]
    match _repair(tmp_path).run(["add-missing"], free_bytes=1 << 40)["add-missing"]:
        case {"agents": 0, "written": 0}:
            pass
        case again:
            pytest.fail(f"The second run found work: {again}")


def test_a_duplicate_stays_with_the_agent_that_has_the_turn(tmp_path: Path) -> None:
    writes = _host(tmp_path / "host")
    for agent in _SESSIONS:
        _book(writes, agent, _SESSIONS[_FIRST], "msg_taken")
        # No Agent has a turn in this session, so nothing says whose call it is.
        _book(writes, agent, "0190a000-0000-7000-8000-000000000003", "msg_unclear")
    before = {agent: _rows(writes, agent) for agent in _SESSIONS}

    expected = {
        "rows": 1,
        "sessions": [
            {
                "session": _SESSIONS[_FIRST],
                "kept_by": str(_FIRST),
                "dropped_from": str(_SECOND),
                "rows": 1,
            }
        ],
        "unresolved_calls": 1,
        "backup_bytes": _ledger(writes, _SECOND).stat().st_size,
    }
    assert _repair(tmp_path).duplicates(write=False) == {**expected, "written": 0}
    assert {agent: _rows(writes, agent) for agent in _SESSIONS} == before

    assert _repair(tmp_path).duplicates(write=True) == {**expected, "written": 1}
    assert _rows(writes, _FIRST) == before[_FIRST]
    assert _rows(writes, _SECOND, _CALLS) == [("msg_unclear", 5)]
    assert _repair(tmp_path).duplicates(write=True)["rows"] == 0

    _undo(tmp_path, writes, "drop-duplicates")
    assert _rows(writes, _SECOND) == before[_SECOND]


def test_only_a_row_without_a_price_gets_one(tmp_path: Path) -> None:
    writes = _host(tmp_path / "host")
    session = _SESSIONS[_FIRST]
    for message, model in (
        ("msg_a_late", _PRICED),
        ("msg_b_set", _PRICED),
        ("msg_c_unknown", _UNKNOWN),
    ):
        _book(writes, _FIRST, session, message, model)
    right = _rows(writes, _FIRST, _COSTS)[0]
    with writes.local_turn_transaction(_FIRST, write=True) as (conn, _):
        _ = conn.execute(
            "UPDATE host_llm_usage_ledger SET cost_usd = NULL, priced = 0 "
            "WHERE call_id LIKE '%msg_a_late'"
        )
        _ = conn.execute(
            "UPDATE host_llm_usage_ledger SET cost_usd = 7.1 WHERE call_id LIKE '%msg_b_set'"
        )
    before = _rows(writes, _FIRST)

    dry = _repair(tmp_path).unpriced(write=False)
    assert (dry["calls"], dry["fillable_rows"], dry["written"]) == (2, 1, 0)
    assert _rows(writes, _FIRST) == before

    assert _repair(tmp_path).unpriced(write=True)["written"] == 1
    assert _rows(writes, _FIRST, _COSTS) == [right, (7.1, 1), (None, 0)]

    left = _repair(tmp_path).unpriced(write=True)
    assert (left["cost_usd"], left["fillable_rows"], left["written"]) == ("no price", 0, 0)
    _undo(tmp_path, writes, "fill-prices")
    assert _rows(writes, _FIRST) == before


def test_only_the_chosen_switch_writes_and_only_with_room_for_its_backup(tmp_path: Path) -> None:
    writes = _host_with_missing_calls(tmp_path)
    _book(writes, _SECOND, _SESSIONS[_FIRST], "msg_booked")
    before = {agent: _rows(writes, agent) for agent in _SESSIONS}
    size = _ledger(writes, _SECOND).stat().st_size

    with pytest.raises(SystemExit, match="Nothing written"):
        _ = _repair(tmp_path).run(["drop-duplicates"], free_bytes=2 * size - 1)
    assert {agent: _rows(writes, agent) for agent in _SESSIONS} == before
    assert not (tmp_path / "host" / "backups").exists()

    report = _repair(tmp_path).run(["drop-duplicates"], free_bytes=2 * size)
    assert _rows(writes, _FIRST) == before[_FIRST]
    assert _rows(writes, _SECOND) == []
    match report["add-missing"]:
        case {"written": 0, "backup_bytes": int() as needed}:
            assert needed > 0
        case other:
            pytest.fail(f"The switch that was not chosen ran: {other}")


def test_the_backup_has_what_is_still_in_the_write_ahead_log(tmp_path: Path) -> None:
    writes = _host_with_missing_calls(tmp_path)
    # A reader that stays open, as in a running Host, keeps new rows out of the main file.
    with closing(sqlite3.connect(_ledger(writes, _FIRST))) as reader:
        _ = reader.execute("BEGIN")
        _ = reader.execute("SELECT * FROM host_llm_usage_ledger").fetchall()
        _book(writes, _FIRST, _SESSIONS[_FIRST], "msg_in_the_log")
        before = _rows(writes, _FIRST)
        assert _repair(tmp_path).missing(write=True)["written"] == 4
    (copy,) = (tmp_path / "host" / "backups").glob(f"**/{_FIRST}/agent.db")
    alone = tmp_path / "alone.db"
    _ = alone.write_bytes(copy.read_bytes())
    with closing(sqlite3.connect(alone)) as conn:
        assert object_sequence(conn.execute(_ALL).fetchall()) == before
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
