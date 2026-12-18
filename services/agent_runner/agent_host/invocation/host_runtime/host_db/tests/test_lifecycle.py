"""The host's own lifecycle rows in host.db and the restart figures derived from them."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from services.agent_runner.agent_host.invocation.host_runtime.host_db.lifecycle import (
    HostLifecycleStore,
    read_lifecycle,
    run_heartbeat,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.schema import (
    HOST_SCHEMA_VERSION,
)
from services.agent_runner.agent_host.lifecycle.host_lifecycle import (
    LifecycleRow,
    StopReason,
    release_of,
    stop_reason,
    summarize_lifecycle,
)

_T0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


class _Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at


def _store(tmp_path: Path, clock: _Clock, boot_id: str = "boot-a") -> HostLifecycleStore:
    return HostLifecycleStore(ensure_host_db(tmp_path / "state"), boot_id, clock.now, False)


def test_start_inserts_one_open_row_and_prunes_rows_past_retention(tmp_path: Path) -> None:
    clock = _Clock(_T0 - timedelta(days=91))
    _store(tmp_path, clock, "boot-old").start(pid=10, release="rel-old")
    clock.at = _T0
    store = _store(tmp_path, clock)

    store.start(pid=42, release="rel-e13ba8595d")

    rows = read_lifecycle(store.host_db, since=_T0 - timedelta(days=365))
    assert rows == (
        LifecycleRow("boot-a", 42, "rel-e13ba8595d", _T0, _T0, stopped_at=None, stop_reason=None),
    )


def test_heartbeat_advances_and_a_row_never_stopped_stays_open(tmp_path: Path) -> None:
    clock = _Clock(_T0)
    store = _store(tmp_path, clock)
    store.start(pid=42, release="rel-a")
    clock.at = _T0 + timedelta(minutes=1)

    store.heartbeat()

    (row,) = read_lifecycle(store.host_db, since=_T0)
    assert row.heartbeat_at == _T0 + timedelta(minutes=1)
    assert (row.stopped_at, row.stop_reason) == (None, None)


@pytest.mark.parametrize("reason", list(StopReason))
def test_stop_records_the_reason_and_the_moment(tmp_path: Path, reason: StopReason) -> None:
    clock = _Clock(_T0)
    store = _store(tmp_path, clock)
    store.start(pid=42, release="rel-a")
    clock.at = _T0 + timedelta(hours=2)

    store.stop(reason)

    (row,) = read_lifecycle(store.host_db, since=_T0)
    assert (row.stopped_at, row.heartbeat_at, row.stop_reason) == (clock.at, clock.at, reason)


def test_a_write_for_an_unknown_boot_fails(tmp_path: Path) -> None:
    store = _store(tmp_path, _Clock(_T0))
    with pytest.raises(LookupError):
        store.heartbeat()


def test_the_table_refuses_a_stop_without_a_reason_and_an_unknown_reason(tmp_path: Path) -> None:
    store = _store(tmp_path, _Clock(_T0))
    store.start(pid=42, release="rel-a")
    with host_db_connection(store.host_db) as conn, pytest.raises(sqlite3.IntegrityError):
        _ = conn.execute("UPDATE host_lifecycle SET stopped_at = heartbeat_at")
    with host_db_connection(store.host_db) as conn, pytest.raises(sqlite3.IntegrityError):
        _ = conn.execute(
            "UPDATE host_lifecycle SET stopped_at = heartbeat_at, stop_reason = 'crashed'"
        )


def test_heartbeat_task_beats_until_stop(tmp_path: Path) -> None:
    clock = _Clock(_T0)
    store = _store(tmp_path, clock)
    store.start(pid=42, release="rel-a")

    async def beat_then_stop() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(run_heartbeat(store, stop, interval_s=0.01))
        clock.at = _T0 + timedelta(minutes=1)
        for _ in range(500):
            if read_lifecycle(store.host_db, since=_T0)[0].heartbeat_at != _T0:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(beat_then_stop())

    assert read_lifecycle(store.host_db, since=_T0)[0].heartbeat_at == _T0 + timedelta(minutes=1)


def test_the_stop_reason_follows_the_exit_and_the_quiesce() -> None:
    assert stop_reason(0, quiesced=True) is StopReason.QUIESCED
    assert stop_reason(0, quiesced=False) is StopReason.SIGNAL
    assert stop_reason(1, quiesced=None) is StopReason.FATAL
    assert stop_reason(1, quiesced=True) is StopReason.FATAL
    with pytest.raises(ValueError, match="quiesce"):
        _ = stop_reason(0, quiesced=None)


def test_release_is_the_release_directory_else_the_commit() -> None:
    sha = "a" * 40
    assert release_of(Path("/h/.meiva/host/releases/rel-e13ba8595d"), sha) == "rel-e13ba8595d"
    assert release_of(Path("/src/Meiva"), sha) == sha
    assert release_of(Path("/src/Meiva"), None) == "unknown"


def _row(
    boot: str,
    started_min: int,
    heartbeat_min: int,
    stopped_min: int | None = None,
    reason: StopReason | None = None,
) -> LifecycleRow:
    def at(minute: int) -> datetime:
        return _T0 + timedelta(minutes=minute)

    return LifecycleRow(
        boot,
        1,
        "rel-a",
        at(started_min),
        at(heartbeat_min),
        None if stopped_min is None else at(stopped_min),
        reason,
    )


def test_summary_counts_restarts_unplanned_and_downtime_in_the_window() -> None:
    rows = [
        # before the window: its successor's predecessor
        _row("a", -100, -61, -60, StopReason.QUIESCED),
        # planned restart: 5 minutes down after a quiesced stop
        _row("b", -55, -31, -30, StopReason.SIGNAL),
        # unplanned (predecessor stopped by a signal without a quiesce): 2 minutes down
        _row("c", -28, -10),
        # unplanned (predecessor never stopped): down from its last heartbeat, 3 minutes
        _row("d", -7, 0),
    ]

    summary = summarize_lifecycle(
        list(reversed(rows)), window_start=_T0 - timedelta(hours=1), window_end=_T0
    )

    assert summary.restarts == 3
    assert summary.unplanned == 2
    assert summary.downtime == timedelta(minutes=10)


def test_the_first_row_ever_is_a_restart_with_no_known_downtime() -> None:
    summary = summarize_lifecycle(
        [_row("a", -10, -1)], window_start=_T0 - timedelta(hours=1), window_end=_T0
    )
    assert (summary.restarts, summary.unplanned, summary.downtime) == (1, 0, timedelta(0))


def test_a_row_pairs_its_stop_and_reason() -> None:
    with pytest.raises(ValueError, match="pair"):
        _ = _row("a", 0, 1, stopped_min=2)


def test_schema_upgrade_from_v15_is_idempotent(tmp_path: Path) -> None:
    state = tmp_path / "state"
    host_db = ensure_host_db(state, applied_at="2026-12-01T00:00:00Z")
    with host_db_connection(host_db) as conn:
        _ = conn.execute("DROP TABLE host_lifecycle")
        _ = conn.execute("DELETE FROM schema_migrations WHERE version = 16")
        _ = conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (15, ?)",
            ("2026-12-01T00:00:00Z",),
        )

    _ = ensure_host_db(state, applied_at="2026-12-18T00:00:00Z")
    _ = ensure_host_db(state, applied_at="2026-12-18T00:05:00Z")

    with host_db_connection(host_db, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM host_lifecycle").fetchone() == (0,)
        versions = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    assert HOST_SCHEMA_VERSION == 16
    assert versions[-2:] == [(15,), (16,)]
