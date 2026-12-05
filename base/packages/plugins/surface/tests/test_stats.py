# meiva:note
# `base.packages.plugins.surface.stats` — the value half of declared status-panel cards.
# Exercised against the session's real Postgres: the contract IS the upsert —
# last write wins on `(plugin, id)`, the status vocabulary is closed, and what a
# plugin's refresh wrote is exactly what the dashboard reads back for the
# console to join against the declaration.
# meiva:link gateway/cluster/docs/ops-surfaces.md

from collections.abc import Iterator
from datetime import UTC, datetime

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from base.config import settings
from base.db import Database, pool
from base.db.code_version_gate import ProcessDbGate
from base.packages.plugins.surface import stats
from base.packages.plugins.surface.stats_types import StatReset


@pytest.fixture
def stat_pool(db_url: str, *, database_gate: ProcessDbGate) -> Iterator[ConnectionPool]:
    """A sanctioned read pool on the session's test DB (caller-owned).

    The pool resolves its target from the settings at construction, so the database
    must already be admitted: `db_url` orders this fixture after that window.
    """
    p = pool(gate=database_gate)
    try:
        yield p
    finally:
        p.close()


def _db_now(database: Database) -> datetime:
    with database.connect() as conn:
        row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None and isinstance(row[0], datetime)
    return row[0]


def test_upsert_and_read_round_trip(stat_pool: ConnectionPool, database: Database) -> None:
    before = _db_now(database)
    stats.upsert(
        database,
        plugin="codex_usage",
        id="codex-zhang0206",
        value="6%",
        detail="94% used · weekly",
        status="warn",
        updated_by="macmini",
    )
    rows = stats.read_all(stat_pool)
    assert len(rows) == 1
    row = rows[0]
    assert (row.plugin, row.id, row.value, row.detail, row.status) == (
        "codex_usage",
        "codex-zhang0206",
        "6%",
        "94% used · weekly",
        "warn",
    )
    assert row.updated_by == "macmini"
    assert row.updated_at.tzinfo is not None
    assert before <= row.updated_at <= _db_now(database)


def test_last_write_wins_on_the_card_key(stat_pool: ConnectionPool, database: Database) -> None:
    """One row per card: the second write replaces value/detail/status in place."""
    stats.upsert(database, plugin="p", id="c", value="1%", status="ok")
    stats.upsert(database, plugin="p", id="c", value="2%", detail="retry", status="error")
    rows = stats.read_all(stat_pool)
    assert [(r.plugin, r.id, r.value, r.detail, r.status) for r in rows] == [
        ("p", "c", "2%", "retry", "error")
    ]


# meiva:note
# Restating a status without re-reading the value must not make the value look fresh.
def test_refresh_stamp_false_keeps_the_age_of_the_value(
    stat_pool: ConnectionPool, database: Database, db_conn: psycopg.Connection
) -> None:
    stats.upsert(database, plugin="p", id="c", value="1%", status="ok")
    db_conn.execute("UPDATE plugin_stats SET updated_at = '2026-01-01T00:00:00Z' WHERE id = 'c'")
    db_conn.commit()
    stats.upsert(
        database, plugin="p", id="c", value="1%", detail="stale", status="warn", refresh_stamp=False
    )
    (row,) = stats.read_all(stat_pool)
    assert (row.value, row.detail, row.status) == ("1%", "stale", "warn")
    assert row.updated_at == datetime(2026, 1, 1, tzinfo=UTC)

    before = _db_now(database)
    stats.upsert(database, plugin="p", id="c", value="2%", status="ok")
    (row,) = stats.read_all(stat_pool)
    assert before <= row.updated_at <= _db_now(database)


def test_refresh_stamp_false_on_a_new_row_still_stamps_it(
    stat_pool: ConnectionPool, database: Database
) -> None:
    before = _db_now(database)
    stats.upsert(database, plugin="p", id="new", value="1%", refresh_stamp=False)
    (row,) = stats.read_all(stat_pool)
    assert before <= row.updated_at <= _db_now(database)


def test_read_all_orders_by_plugin_then_id(stat_pool: ConnectionPool, database: Database) -> None:
    stats.upsert(database, plugin="b", id="z", value="1")
    stats.upsert(database, plugin="a", id="y", value="2")
    stats.upsert(database, plugin="a", id="x", value="3")
    assert [(r.plugin, r.id) for r in stats.read_all(stat_pool)] == [
        ("a", "x"),
        ("a", "y"),
        ("b", "z"),
    ]


def test_null_detail_stays_null(stat_pool: ConnectionPool, database: Database) -> None:
    stats.upsert(database, plugin="p", id="c", value="42")
    assert stats.read_all(stat_pool)[0].detail is None


def test_writer_validation_refuses_what_the_panel_cannot_render(
    db_conn: psycopg.Connection,
    database: Database,
) -> None:
    with pytest.raises(ValueError, match="non-empty string"):
        stats.upsert(database, plugin="p", id="c", value="  ")
    with pytest.raises(ValueError, match="exceeds"):
        stats.upsert(database, plugin="p", id="c", value="x" * (stats.MAX_VALUE_CHARS + 1))
    with pytest.raises(ValueError, match="exceeds"):
        stats.upsert(
            database,
            plugin="p",
            id="c",
            value="ok",
            detail="y" * (settings.display.plugin_stats_max_detail_chars + 1),
        )
    with pytest.raises(ValueError, match="not one of"):
        stats.upsert(database, plugin="p", id="c", value="ok", status="empty")
    with pytest.raises(ValueError, match="non-empty string"):
        stats.upsert(database, plugin="", id="c", value="ok")


def test_detail_cap_follows_config(db_conn: psycopg.Connection, database: Database) -> None:
    """The detail cap is cluster config, resolved per call: a shortened cap
    rejects what the default would accept (task #3696)."""
    stats.upsert(database, plugin="p", id="c", value="ok", detail="y" * 10, detail_cap=10)
    with pytest.raises(ValueError, match="exceeds"):
        stats.upsert(database, plugin="p", id="c", value="ok", detail="y" * 11, detail_cap=10)


def test_the_default_detail_cap_is_the_configured_one(
    db_conn: psycopg.Connection, database: Database
) -> None:
    cap = settings.display.plugin_stats_max_detail_chars
    stats.upsert(database, plugin="p", id="c", value="ok", detail="y" * cap)
    with pytest.raises(ValueError, match="exceeds"):
        stats.upsert(database, plugin="p", id="c", value="ok", detail="y" * (cap + 1))


def test_reset_instants_round_trip_and_clear(stat_pool: ConnectionPool, database: Database) -> None:
    reset = StatReset(label="5h", resets_at=datetime(2027, 1, 1, tzinfo=UTC))
    stats.upsert(database, plugin="p", id="reset", value="20%", resets=(reset,))
    (row,) = stats.read_all(stat_pool)
    assert StatReset.model_validate(row.resets[0]) == reset
    stats.upsert(database, plugin="p", id="reset", value="30%")
    (row,) = stats.read_all(stat_pool)
    assert row.resets == []


@pytest.mark.parametrize(
    "payload",
    [
        {"label": "", "resets_at": "2027-01-01T00:00:00Z"},
        {"label": "x" * 65, "resets_at": "2027-01-01T00:00:00Z"},
        {"label": "5h", "resets_at": "2027-01-01T00:00:00"},
        {"label": "5h", "resets_at": "bad"},
    ],
)
def test_reset_boundary_rejects_invalid_labels_and_instants(payload: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        StatReset.model_validate(payload)
