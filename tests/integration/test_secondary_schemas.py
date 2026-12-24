from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from stat import S_IMODE

import pytest

from base.db.sqlite.schema import SchemaVersionError, SqliteSchema
from meiva_harness.storage.schema import CALL_JOURNAL_DB, MEIVA_HARNESS_DB
from meiva_meta_harness.storage.schemas.browser_sessions import BROWSER_SESSIONS_DB
from meiva_meta_harness.storage.schemas.runtime_changes import RUNTIME_CHANGES_DB
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB
from meiva_meta_harness.storage.schemas.shells import SHELLS_DB


@pytest.mark.parametrize(
    ("filename", "schema", "objects"),
    [
        (
            "meiva_harness.db",
            MEIVA_HARNESS_DB,
            [
                ("index", "sqlite_autoindex_consumed_inputs_1"),
                ("index", "sqlite_autoindex_consumed_inputs_2"),
                ("table", "consumed_inputs"),
                ("table", "meiva_harness_checkpoint_blobs"),
                ("table", "meiva_harness_checkpoint_writes"),
                ("table", "meiva_harness_checkpoints"),
            ],
        ),
        (
            "model_calls.db",
            CALL_JOURNAL_DB,
            [
                ("index", "idx_model_calls_input_key"),
                ("index", "sqlite_autoindex_model_calls_1"),
                ("table", "model_calls"),
            ],
        ),
        (
            "shells.sqlite3",
            SHELLS_DB,
            [("table", "agent_shell_counters"), ("table", "agent_shells")],
        ),
        (
            "runtime-overrides.sqlite3",
            RUNTIME_OVERRIDES_DB,
            [
                ("index", "sqlite_autoindex_host_runtime_overrides_1"),
                ("table", "host_runtime_overrides"),
            ],
        ),
        (
            "runtime-changes.sqlite3",
            RUNTIME_CHANGES_DB,
            [
                ("index", "sqlite_autoindex_host_runtime_changes_1"),
                ("table", "host_runtime_changes"),
            ],
        ),
        (
            "node-browser-sessions.sqlite3",
            BROWSER_SESSIONS_DB,
            [("index", "sqlite_autoindex_browser_sessions_1"), ("table", "browser_sessions")],
        ),
    ],
)
def test_secondary_schema_contract(
    tmp_path: Path, filename: str, schema: SqliteSchema, objects: list[tuple[str, str]]
) -> None:
    database = tmp_path / filename
    schema.ensure(database, darwin=False, timeout_s=0)

    with schema.read(database, timeout_s=0) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert (
            conn.execute("SELECT type, name FROM sqlite_schema ORDER BY type, name").fetchall()
            == objects
        )
        assert conn.execute(
            """
            SELECT group_concat(sql || ';', char(10) || char(10) ORDER BY rowid)
            FROM sqlite_schema
            WHERE name NOT LIKE 'sqlite_%'
            """
        ).fetchone() == (schema.ddl.strip(),)

    with schema.write(database, darwin=False, timeout_s=0):
        for suffix in ("", "-wal", "-shm"):
            assert S_IMODE(Path(f"{database}{suffix}").stat().st_mode) == 0o600

    with closing(connect(database, autocommit=True)) as conn:
        _ = conn.execute("PRAGMA user_version = 0")
    before = database.read_bytes()

    error = "SQLite schema version 0, expected 1"
    with pytest.raises(SchemaVersionError, match=error):
        schema.ensure(database, darwin=False, timeout_s=0)
    with pytest.raises(SchemaVersionError, match=error), schema.read(database, timeout_s=0):
        pytest.fail("read accepted a mismatched schema version")
    with (
        pytest.raises(SchemaVersionError, match=error),
        schema.write(database, darwin=False, timeout_s=0),
    ):
        pytest.fail("write accepted a mismatched schema version")
    assert database.read_bytes() == before
