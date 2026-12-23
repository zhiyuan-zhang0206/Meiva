from __future__ import annotations

import json
import sqlite3
import stat
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.db.sqlite.schema import SchemaVersionError
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.agent_host.invocation.host_local import HOST_DB_BUSY_TIMEOUT_MS
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import (
    ensure_host_db,
    host_db_connection,
    mcp_subscriptions,
    oauth_store,
    record_attention_focus,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_8 import (
    downgrade_attention_to_version_11,
    downgrade_host_to_version_10,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.version_4 import (
    downgrade_to_version_4,
    downgrade_to_version_6,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import (
    read_stored_registry,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    insert_schedule,
)
from meiva_meta_harness.storage.schemas.host import HOST_DB_VERSION
from meiva_meta_harness.storage.schemas.turn_activity import USER_SENDS_DB

_SCHEMA_ROWS = TypeAdapter(list[tuple[str, str]])
_ENTRY_ROWS = TypeAdapter(list[tuple[str, str]])
EXPECTED_HOST_TABLES = frozenset(
    {
        "subscription_balances",
        "user_attention_spans",
        "mcp_oauth_clients",
        "mcp_oauth_codes",
        "mcp_oauth_tokens",
        "host_agent_registry",
        "host_registry_documents",
        "schedules",
        "schedule_runs",
        "fleet_aliases",
        "mcp_event_subscriptions",
        "mcp_agent_contacts",
        "bridge_bindings",
    }
)
EXPECTED_HOST_INDEXES = frozenset(
    {
        "idx_user_attention_window",
        "bridge_bindings_current",
        "bridge_native_current",
    }
)


def _schema_objects(conn: sqlite3.Connection) -> tuple[frozenset[str], frozenset[str]]:
    rows = object_sequence(
        conn.execute(
            "SELECT type, name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
    )
    tables: set[str] = set()
    indexes: set[str] = set()
    for row in rows:
        match row:
            case ("table", str() as name):
                tables.add(name)
            case ("index", str() as name):
                indexes.add(name)
            case _:
                raise AssertionError(f"unexpected sqlite_schema row: {row!r}")
    return frozenset(tables), frozenset(indexes)


def _assert_wal_and_busy_timeout(conn: sqlite3.Connection) -> None:
    match object_of(conn.execute("PRAGMA journal_mode").fetchone):
        case (str() as mode,):
            assert mode.lower() == "wal"
        case other:
            raise AssertionError(f"unexpected journal_mode: {other!r}")
    match object_of(conn.execute("PRAGMA busy_timeout").fetchone):
        case (int() as busy_val,):
            assert busy_val >= HOST_DB_BUSY_TIMEOUT_MS
        case other:
            raise AssertionError(f"unexpected busy_timeout: {other!r}")


def test_fresh_host_db_installs_target_schema_with_private_permissions(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    host_db = ensure_host_db(state_dir)

    assert host_db == state_dir / "host.db"
    assert stat.S_IMODE(host_db.stat().st_mode) == 0o600
    assert ensure_host_db(state_dir) == host_db

    with host_db_connection(host_db, read_only=True) as conn:
        _assert_wal_and_busy_timeout(conn)
        assert conn.execute("PRAGMA user_version").fetchone() == (HOST_DB_VERSION,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        tables, indexes = _schema_objects(conn)
        assert tables == EXPECTED_HOST_TABLES
        assert indexes == EXPECTED_HOST_INDEXES


def test_host_writes_do_not_create_tables_after_ensure(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    with host_db_connection(host_db, read_only=True) as conn:
        before = _schema_objects(conn)

    now = datetime(2026, 1, 1, tzinfo=UTC)
    now_text = now.isoformat()
    target = UUID("0190a000-0000-7000-8000-000000000001")
    with host_db_connection(host_db) as conn:
        record_attention_focus(
            conn,
            host="mini",
            client_id="browser-fixture",
            agent_uuid=target,
            at=now,
            span_id="span-fixture",
        )
        _ = oauth_store.register_oauth_client(
            conn,
            client_id="fixture-client",
            client_name="Fixture Client",
            redirect_uris=("https://example.invalid",),
            now=now_text,
        )
        assert oauth_store.assign_client_agent(conn, "fixture-client", str(target))
        _ = conn.execute(
            "UPDATE mcp_oauth_clients SET wakeability='wakeable' WHERE client_id='fixture-client'"
        )
        _ = mcp_subscriptions.create_subscription(
            conn,
            subscription_id="sub-fixture",
            client_id="fixture-client",
            agent_uuid=str(target),
            event_types=("inbox_message",),
            delivery_mode="webhook",
            webhook_url="https://example.invalid/hook",
            hmac_secret="fixture-secret",  # noqa: S106
            now=now_text,
        )
        _ = insert_schedule(
            conn,
            NewSchedule(
                name="ping",
                description=None,
                trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=60),
                action="message",
                timeout_seconds=60,
                next_fire_at=now,
                created_by=None,
                target_agent_uuid=str(target),
                message="hi",
            ),
            now=now,
        )
    store = FleetAliasStore(host_db, "mini", darwin=False, timeout_s=2, clock=time.time)
    claim = "mini:fixture"
    assert store.reserve(target, 1, claim)
    assert store.settle(claim)

    with host_db_connection(host_db, read_only=True) as conn:
        assert _schema_objects(conn) == before
        assert conn.execute("PRAGMA user_version").fetchone() == (HOST_DB_VERSION,)


def test_oauth_wakeability_gates_webhook_subscriptions(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    client_id = "fixture-client"
    agent_uuid = "0190a000-0000-7000-8000-000000000001"
    first = "2026-12-20T10:30:00Z"
    with host_db_connection(host_db) as conn:
        _ = oauth_store.register_oauth_client(
            conn,
            client_id=client_id,
            client_name="Cloud",
            redirect_uris=("https://example.invalid",),
            now=first,
        )
        client = oauth_store.get_oauth_client(conn, client_id)
        assert client is not None and client.wakeability == "pull-only"
        assert oauth_store.assign_client_agent(conn, client_id, agent_uuid)
        assert not oauth_store.assign_client_agent(
            conn, client_id, "0190a000-0000-7000-8000-000000000002"
        )

        def subscribe() -> None:
            _ = mcp_subscriptions.create_subscription(
                conn,
                subscription_id="sub-fixture",
                client_id=client_id,
                agent_uuid=agent_uuid,
                event_types=("inbox_message",),
                delivery_mode="webhook",
                webhook_url="https://example.invalid/hook",
                hmac_secret=None,
                now=first,
            )

        with pytest.raises(ValueError, match="wakeable"):
            subscribe()
        _ = conn.execute("UPDATE mcp_oauth_clients SET wakeability='wakeable'")
        subscribe()
        assert len(mcp_subscriptions.list_subscriptions(conn, agent_uuid=agent_uuid)) == 1
        _ = conn.execute("UPDATE mcp_oauth_clients SET wakeability='pull-only'")
        assert mcp_subscriptions.list_subscriptions(conn, agent_uuid=agent_uuid) == ()


def test_version_5_cloud_agents_keep_their_last_inbox_pull_as_last_contact(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    host_db = ensure_host_db(state_dir)
    downgrade_to_version_6(host_db)
    pulled = "0190a000-0000-7000-8000-000000000001"
    only_notified = "0190a000-0000-7000-8000-000000000002"
    first, last = "2026-12-20T08:00:00+00:00", "2026-12-21T09:30:00+00:00"
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.execute("DROP TABLE mcp_agent_contacts")
        _ = conn.executemany(
            "INSERT INTO mcp_inbox_observations VALUES ('client', ?, ?, ?, ?)",
            [(pulled, 1, None, last), (pulled, 2, None, first), (only_notified, 1, last, None)],
        )
        _ = conn.execute("PRAGMA user_version = 5")

    assert ensure_host_db(state_dir) == host_db

    assert mcp_subscriptions.read_last_contact(host_db, UUID(pulled)) == datetime(
        2026, 12, 21, 9, 30, tzinfo=UTC
    )
    assert mcp_subscriptions.read_last_contact(host_db, UUID(only_notified)) is None
    assert _schema_sql(host_db) == _schema_sql(ensure_host_db(tmp_path / "fresh"))


@pytest.mark.parametrize("version", [0, 1, 2, 3, HOST_DB_VERSION + 1])
def test_wrong_version_host_db_fails_owner_readers_without_modification(
    tmp_path: Path, version: int
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    host_db = state_dir / "host.db"
    with sqlite3.connect(host_db) as conn:
        _ = conn.execute("CREATE TABLE legacy (id INTEGER PRIMARY KEY)")
        _ = conn.execute(f"PRAGMA user_version = {version}")
    before = host_db.read_bytes()

    with pytest.raises(SchemaVersionError):
        _ = ensure_host_db(state_dir)
    with (
        pytest.raises(SchemaVersionError),
        host_db_connection(host_db, read_only=True),
    ):
        pytest.fail("read accepted a mismatched host.db version")
    with pytest.raises(SchemaVersionError), host_db_connection(host_db):
        pytest.fail("write accepted a mismatched host.db version")
    with pytest.raises(SchemaVersionError):
        _ = read_stored_registry(host_db)

    assert host_db.read_bytes() == before


_ROOT = "0190a000-0000-7000-8000-000000000011"
_IMPORTED = "0190a000-0000-7000-8000-000000000012"
_BORN = "0190a000-0000-7000-8000-000000000013"
_ADOPTED = "0190a000-0000-7000-8000-000000000014"
_REMOTE = "0190a000-0000-7000-8000-000000000015"


def _facts(spawner: str, label: str, *, shown: bool) -> dict[str, JsonValue]:
    return {
        "label": label,
        "spawner": spawner,
        "display_to_user": shown,
        "last_active_at": "2026-12-13T08:08:30Z",
        "original_machine": "mini",
    }


def _version_4_host(
    state_dir: Path, *, imported: list[tuple[int, str]], remote: list[tuple[str, int]]
) -> Path:
    """Two imported Agents, one born to an Agent, one born to an external caller, one route."""
    host_db = ensure_host_db(state_dir)
    downgrade_to_version_4(host_db)
    entries: list[tuple[str, str, dict[str, JsonValue]]] = [
        (_ROOT, "configured", {"directory_facts": _facts("user", "", shown=True)}),
        (_IMPORTED, "configured", {"directory_facts": _facts("agent:211", "Output", shown=False)}),
        (
            _BORN,
            "managed",
            {"managed_birth": {"parent": _IMPORTED, "alias": 9121, "label": "born"}},
        ),
        (
            _ADOPTED,
            "managed",
            {"managed_birth": {"spawner": _ROOT, "alias": 9125, "display_to_user": False}},
        ),
        (_REMOTE, "route", {"host_node": "air"}),
    ]
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.execute(
            "UPDATE host_registry_documents SET body_json = ? WHERE name = 'legacy_aliases'",
            (json.dumps([{"alias": alias, "agent": agent} for alias, agent in imported]),),
        )
        _ = conn.execute(
            "INSERT INTO host_registry_documents VALUES ('archived_agent_parents', '{}', '')"
        )
        _ = conn.executemany("INSERT INTO host_remote_agent_numbers VALUES (?, ?)", remote)
        _ = conn.executemany(
            "INSERT INTO host_agent_numbers VALUES (?, ?)", [(_BORN, 9121), (_ADOPTED, 9125)]
        )
        _ = conn.executemany(
            "INSERT INTO host_agent_registry (agent_uuid, kind, status, display_to_user, "
            "entry_json, position, created_at, updated_at) VALUES (?, ?, ?, 1, ?, ?, '', '')",
            [
                (
                    agent,
                    kind,
                    "remote" if kind == "route" else "active",
                    json.dumps({"agent": agent, "host_node": "mini"} | facts),
                    position,
                )
                for position, (agent, kind, facts) in enumerate(entries)
            ],
        )
    return host_db


def _schema_sql(host_db: Path) -> dict[str, str]:
    with closing(sqlite3.connect(host_db)) as conn:
        rows = _SCHEMA_ROWS.validate_python(
            object_of(
                conn.execute(
                    "SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name"
                ).fetchall
            )
        )
    return {name: " ".join(sql.replace('"', "").split()) for name, sql in rows}


def test_version_4_agents_keep_their_parent_label_and_visibility(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    host_db = _version_4_host(
        state_dir,
        imported=[(211, _ROOT), (2101, _IMPORTED), (9121, _BORN)],
        remote=[(_REMOTE, 9122), (_ROOT, 211)],
    )

    assert ensure_host_db(state_dir) == host_db

    with host_db_connection(host_db, read_only=True) as conn:
        rows = _ENTRY_ROWS.validate_python(
            object_of(
                conn.execute(
                    "SELECT agent_uuid, entry_json FROM host_agent_registry ORDER BY position"
                ).fetchall
            )
        )
        assert (
            object_of(
                conn.execute(
                    "SELECT name FROM host_registry_documents "
                    "WHERE name IN ('legacy_aliases', 'archived_agent_parents')"
                ).fetchall
            )
            == []
        )
    assert [(agent, json.loads(entry)) for agent, entry in rows] == [
        (_ROOT, _named(_ROOT, None, None, shown=True)),
        (_IMPORTED, _named(_IMPORTED, _ROOT, "Output", shown=False)),
        (_BORN, _named(_BORN, _IMPORTED, "born", shown=True)),
        (_ADOPTED, _named(_ADOPTED, _ROOT, None, shown=False)),
    ]
    assert _schema_sql(host_db) == _schema_sql(ensure_host_db(tmp_path / "fresh"))


def _named(agent: str, parent: str | None, label: str | None, *, shown: bool) -> dict[str, object]:
    return {"agent": agent, "parent": parent, "label": label, "display_to_user": shown}


@pytest.mark.parametrize(
    ("imported", "remote", "refusal"),
    [
        pytest.param([(211, _ROOT)], [(_ROOT, 212)], ValueError, id="one-agent-two-numbers"),
        pytest.param([(211, _ROOT), (9121, _REMOTE)], [], sqlite3.IntegrityError, id="one-number"),
        pytest.param([(211, _ROOT), (77, _BORN)], [], ValueError, id="birth-under-another-number"),
    ],
)
def test_version_4_numbers_that_disagree_stop_the_migration(
    tmp_path: Path,
    imported: list[tuple[int, str]],
    remote: list[tuple[str, int]],
    refusal: type[Exception],
) -> None:
    state_dir = tmp_path / "state"
    host_db = _version_4_host(state_dir, imported=imported, remote=remote)
    before = _dump(host_db)
    with pytest.raises(refusal):
        _ = ensure_host_db(state_dir)
    assert _dump(host_db) == before


def _dump(host_db: Path) -> list[str]:
    with closing(sqlite3.connect(host_db)) as conn:
        return [*conn.iterdump(), str(object_of(conn.execute("PRAGMA user_version").fetchone))]


_VERSION_10_ROWS: list[tuple[str, str, str, dict[str, JsonValue]]] = [
    (_ROOT, "configured", "active", {"agent": _ROOT, "host_node": "mini"}),
    (_REMOTE, "route", "remote", {"agent": _REMOTE, "host_node": "air"}),
    (_BORN, "managed", "active", {"agent": _BORN, "host_node": "mini"}),
    (_ADOPTED, "managed", "active", {"agent": _ADOPTED, "host_node": "mini"}),
    (_IMPORTED, "configured", "active", {"agent": _IMPORTED, "record_free": True}),
]


def test_a_version_10_registry_keeps_the_agents_it_has_and_says_who_runs_each(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    host_db = ensure_host_db(state_dir)
    downgrade_host_to_version_10(host_db)
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.executemany(
            "INSERT INTO host_agent_registry (agent_uuid, kind, status, entry_json, position) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (agent, kind, status, json.dumps(entry), seat)
                for seat, (agent, kind, status, entry) in enumerate(_VERSION_10_ROWS)
            ],
        )
        _ = conn.executemany(
            "INSERT INTO bridge_bindings VALUES (?, ?, 'codex', ?, ?)",
            [("a" * 32, _BORN, "one", "active"), ("b" * 32, _ADOPTED, "two", "revoked")],
        )

    assert ensure_host_db(state_dir) == host_db

    with host_db_connection(host_db, read_only=True) as conn:
        rows = object_sequence(
            conn.execute(
                "SELECT agent_uuid, runner, entry_json FROM host_agent_registry ORDER BY position"
            ).fetchall()
        )
    assert rows == [
        (agent, runner, json.dumps({"agent": agent}, separators=(",", ":")))
        for agent, runner in [
            (_ROOT, "host"),
            (_BORN, "bridge"),
            (_ADOPTED, "bridge"),
            (_IMPORTED, "cloud"),
        ]
    ]
    assert _schema_sql(host_db) == _schema_sql(ensure_host_db(tmp_path / "fresh"))


def test_a_version_6_host_opens_with_no_alias(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    host_db = ensure_host_db(state_dir)
    downgrade_to_version_6(host_db)
    numbering = {"source_sha256": "a" * 64, "frozen_maximum": 9000, "slots": [["mini", 0]]}
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.execute("INSERT INTO host_agent_numbers VALUES (?, 9001)", (_BORN,))
        _ = conn.execute("INSERT INTO host_agent_number_head VALUES (1, 'mini', 1)")
        _ = conn.execute(
            "INSERT INTO host_registry_documents VALUES ('agent_numbering', ?, '')",
            (json.dumps(numbering),),
        )

    assert ensure_host_db(state_dir) == host_db

    store = FleetAliasStore(host_db, "mini", darwin=False, timeout_s=2, clock=time.time)
    assert store.snapshot() == ({}, {})
    with closing(sqlite3.connect(host_db)) as conn:
        assert conn.execute("SELECT name FROM host_registry_documents").fetchall() == []
    assert _schema_sql(host_db) == _schema_sql(ensure_host_db(tmp_path / "fresh"))


def test_the_attention_rows_that_named_an_alias_are_dropped_on_upgrade(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    downgrade_attention_to_version_11(host_db)
    at = "2026-12-20T10:30:00.000000Z"
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.executemany(
            "INSERT INTO user_attention_spans VALUES (?, 'mini', 'tab', ?, ?, ?, ?)",
            [("aliased", 7, at, at, at), ("away", None, at, at, at)],
        )
        _ = conn.execute("PRAGMA user_version = 11")

    _ = ensure_host_db(tmp_path / "state")

    with host_db_connection(host_db, read_only=True) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (HOST_DB_VERSION,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert _schema_objects(conn) == (EXPECTED_HOST_TABLES, EXPECTED_HOST_INDEXES)
        assert conn.execute("SELECT span_id, agent_uuid FROM user_attention_spans").fetchall() == [
            ("away", None)
        ]


def test_the_recorded_sends_that_named_an_alias_are_dropped_on_upgrade(tmp_path: Path) -> None:
    database = tmp_path / "turn-activity.sqlite3"
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript(
            "CREATE TABLE user_sends (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "agent_id INTEGER NOT NULL, sent_at TEXT NOT NULL) STRICT;"
            "CREATE INDEX user_sends_window ON user_sends(sent_at);"
            "INSERT INTO user_sends (agent_id, sent_at) VALUES (7, '2026-12-20T10:30:00Z');"
            "PRAGMA user_version = 1;"
        )

    USER_SENDS_DB.ensure(database, darwin=False, timeout_s=2)

    with USER_SENDS_DB.read(database, timeout_s=2) as conn:
        assert conn.execute("SELECT id, agent_uuid, sent_at FROM user_sends").fetchall() == []
