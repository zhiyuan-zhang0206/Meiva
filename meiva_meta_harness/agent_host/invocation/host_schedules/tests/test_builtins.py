import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.db.sqlite.schema import ensure_database
from meiva_meta_harness.agent_host.invocation.host_schedules.builtins import (
    Builtin,
    BuiltinsReconciled,
    reconcile_builtins,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    read_schedules,
    set_schedule_enabled,
)
from meiva_meta_harness.storage.schemas.host import HOST_DB

_T0 = datetime(2026, 12, 18, 1, 0, tzinfo=UTC)
_DAILY = Builtin("daily", "Daily report", "cron", "0 5 * * *", None, 600)
_POLL = Builtin("poll", "Poll", "every", None, 600, 60)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    database = tmp_path / "host.db"
    ensure_database(database, HOST_DB, darwin=False, timeout_s=0)
    connection = sqlite3.connect(database, isolation_level=None)
    try:
        yield connection
    finally:
        connection.close()


def _rows(conn: sqlite3.Connection) -> dict[str, tuple[object, ...]]:
    return {
        row.name: (
            row.script_ref,
            row.enabled,
            row.trigger.timezone,
            row.trigger.cron_expr,
            row.timeout_seconds,
            row.next_fire_at,
        )
        for row in read_schedules(conn)
    }


def test_a_missing_builtin_is_created_disabled_in_the_host_zone(conn: sqlite3.Connection) -> None:
    done = reconcile_builtins(conn, [_DAILY, _POLL], timezone="Asia/Shanghai", now=_T0)
    assert done == BuiltinsReconciled(("daily", "poll"), (), ())
    assert _rows(conn) == {
        "daily": ("builtin:daily", False, "Asia/Shanghai", "0 5 * * *", 600, None),
        "poll": ("builtin:poll", False, "Asia/Shanghai", None, 60, None),
    }
    again = reconcile_builtins(conn, [_DAILY, _POLL], timezone="UTC", now=_T0)
    assert again == BuiltinsReconciled((), (), ())


def test_a_release_change_keeps_the_user_choice_and_reschedules(
    conn: sqlite3.Connection,
) -> None:
    _ = reconcile_builtins(conn, [_DAILY, _POLL], timezone="Asia/Shanghai", now=_T0)
    [daily] = [row for row in read_schedules(conn) if row.name == "daily"]
    set_schedule_enabled(
        conn, daily.id, next_fire_at=datetime(2026, 12, 18, 21, tzinfo=UTC), now=_T0
    )
    moved = Builtin("daily", "Daily report at six", "cron", "0 6 * * *", None, 900)
    done = reconcile_builtins(conn, [moved], timezone="UTC", now=_T0)
    assert done == BuiltinsReconciled((), ("daily",), ("poll",))
    # Still enabled, still in the zone it was created in, next slot from the new cron.
    assert _rows(conn) == {
        "daily": (
            "builtin:daily",
            True,
            "Asia/Shanghai",
            "0 6 * * *",
            900,
            datetime(2026, 12, 18, 22, tzinfo=UTC),
        )
    }


def test_rows_that_are_not_builtins_are_left_alone(conn: sqlite3.Connection) -> None:
    _ = reconcile_builtins(conn, [_DAILY], timezone="UTC", now=_T0)
    _ = conn.execute("UPDATE schedules SET script_ref = NULL, script_text = 'pass', name = 'own'")
    done = reconcile_builtins(conn, [], timezone="UTC", now=_T0)
    assert done == BuiltinsReconciled((), (), ())
    assert list(_rows(conn)) == ["own"]


def test_a_dropped_builtin_an_user_enabled_is_kept_with_the_reason(
    conn: sqlite3.Connection,
) -> None:
    _ = reconcile_builtins(conn, [_DAILY, _POLL], timezone="UTC", now=_T0)
    [daily] = [row for row in read_schedules(conn) if row.name == "daily"]
    set_schedule_enabled(conn, daily.id, next_fire_at=_T0, now=_T0)

    done = reconcile_builtins(conn, [], timezone="UTC", now=_T0)

    assert done == BuiltinsReconciled((), (), ("poll",), ("daily",))
    [kept] = read_schedules(conn)
    assert kept.name == "daily" and kept.enabled
    assert kept.last_error is not None and "no longer shipped" in kept.last_error


def test_a_builtin_that_is_shipped_again_is_no_longer_called_dropped(
    conn: sqlite3.Connection,
) -> None:
    _ = reconcile_builtins(conn, [_DAILY], timezone="UTC", now=_T0)
    _ = conn.execute("UPDATE schedules SET created_by = 'user'")
    _ = reconcile_builtins(conn, [], timezone="UTC", now=_T0)

    _ = reconcile_builtins(conn, [_DAILY], timezone="UTC", now=_T0)

    [daily] = read_schedules(conn)
    assert daily.last_error is None


def test_a_dropped_builtin_that_ran_is_kept_even_when_disabled(conn: sqlite3.Connection) -> None:
    _ = reconcile_builtins(conn, [_DAILY], timezone="UTC", now=_T0)
    _ = conn.execute("UPDATE schedules SET last_fired_at = '2026-12-18T00:00:00+00:00'")

    done = reconcile_builtins(conn, [], timezone="UTC", now=_T0)

    assert done == BuiltinsReconciled((), (), (), ("daily",))
    assert [row.name for row in read_schedules(conn)] == ["daily"]


def test_a_builtin_ref_the_release_did_not_create_is_never_deleted(
    conn: sqlite3.Connection,
) -> None:
    _ = reconcile_builtins(conn, [_DAILY], timezone="UTC", now=_T0)
    _ = conn.execute("UPDATE schedules SET created_by = 'user'")

    done = reconcile_builtins(conn, [], timezone="UTC", now=_T0)

    assert done.deleted == () and done.kept == ("daily",)
