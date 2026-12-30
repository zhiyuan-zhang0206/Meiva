"""The Meiva Harness database records consumed inputs and checkpoint resolutions."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection

import pytest

from base.api_contracts.harness.arp.jsonl import RecordBatch, RecordRequest, input_uuid
from base.db.sqlite.schema import SchemaVersionError, SqliteSchema, ensure_database
from meiva_harness.storage.record import ConsumedInput, record_consumed_inputs
from meiva_harness.storage.schema import CALL_JOURNAL_DB, MEIVA_HARNESS_DB
from meiva_harness.tests.consumed_inputs import consumed_input_keys


def _record(key: str, inbox_id: int, *, checkpoint: str = "cp-1") -> ConsumedInput:
    return ConsumedInput(
        inbox_id=inbox_id,
        input_key=key,
        claimed_at=datetime(2026, 1, 1, tzinfo=UTC),
        checkpoint_id=checkpoint,
        consumed_at=datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
    )


def test_consumed_inputs_are_durable_and_idempotent(tmp_path: Path) -> None:
    database = tmp_path / "meiva_harness.db"
    first, second = "a" * 64, "b" * 64
    MEIVA_HARNESS_DB.ensure(database, darwin=False, timeout_s=1)
    with MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=1) as conn:
        record_consumed_inputs(conn, (_record(first, 1),))
        record_consumed_inputs(conn, (_record(first, 1),))
    with MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn:
        assert consumed_input_keys(conn, (first, second)) == frozenset({first})
        assert consumed_input_keys(conn, ()) == frozenset()
        row = conn.execute(
            "SELECT input_uuid, inbox_id, input_key, checkpoint_id FROM consumed_inputs"
        ).fetchall()
        assert row == [(input_uuid(first), 1, first, "cp-1")]
    with MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=1) as conn:
        record_consumed_inputs(conn, (_record(first, 1, checkpoint="cp-2"),))
    with MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn:
        row = conn.execute(
            "SELECT input_uuid, inbox_id, input_key, checkpoint_id FROM consumed_inputs"
        ).fetchall()
        assert row == [(input_uuid(first), 1, first, "cp-2")]
    with (
        MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=1) as conn,
        pytest.raises(ValueError, match="different input"),
    ):
        record_consumed_inputs(conn, (_record(first, 2),))


def test_a_consumed_input_requires_a_write_transaction(tmp_path: Path) -> None:
    database = tmp_path / "meiva_harness.db"
    MEIVA_HARNESS_DB.ensure(database, darwin=False, timeout_s=1)
    with (
        MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn,
        pytest.raises(RuntimeError, match="write transaction"),
    ):
        record_consumed_inputs(conn, (_record("a" * 64, 1),))


def test_record_reader_distinguishes_unsealed_consumption_from_absence(tmp_path: Path) -> None:
    from meiva_harness.record_wire import database_path, read_records
    from meiva_harness.tests.spec_fixture import AGENT, THREAD

    home = tmp_path.resolve()
    database = database_path(home, AGENT)
    database.parent.mkdir(parents=True)
    MEIVA_HARNESS_DB.ensure(database, darwin=False, timeout_s=1)
    with MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=1) as conn:
        record_consumed_inputs(conn, (_record("first", 1),))
    batch = read_records(
        RecordRequest(
            version=3,
            type="read_records",
            agent=AGENT,
            thread_id=THREAD,
            meiva_home=home,
            input_keys=("first", "missing"),
            turn_refs=(),
        )
    )
    assert batch.turns == ()
    assert batch.consumed_without_final == ("first",)
    assert batch.missing_input_keys == ("missing",)


def _request(home: Path) -> RecordRequest:
    from meiva_harness.tests.spec_fixture import AGENT, THREAD

    return RecordRequest(
        version=3,
        type="read_records",
        agent=AGENT,
        thread_id=THREAD,
        meiva_home=home,
        input_keys=("first",),
        turn_refs=(),
        after_seq=0,
    )


def test_databases_still_being_created_read_as_no_records(tmp_path: Path) -> None:
    from meiva_harness.record_wire import call_journal_path, database_path, read_records
    from meiva_harness.tests.spec_fixture import AGENT

    request = _request(tmp_path.resolve())
    absent = read_records(request)
    assert absent.missing_input_keys == ("first",)
    database = database_path(request.meiva_home, AGENT)
    journal = call_journal_path(request.meiva_home, AGENT)
    database.parent.mkdir(parents=True)
    seen: list[RecordBatch] = []

    def read(_conn: Connection) -> None:
        seen.append(read_records(request))

    def install(
        schema: SqliteSchema, path: Path, before_commit: Callable[[Connection], None]
    ) -> None:
        ensure_database(path, schema, darwin=False, timeout_s=1, initialize=before_commit)

    for path in (database, journal):
        path.touch(mode=0o600)
        seen.append(read_records(request))
    install(MEIVA_HARNESS_DB, database, lambda _: install(CALL_JOURNAL_DB, journal, read))
    assert seen == [absent] * 3


@pytest.mark.parametrize("schema", [MEIVA_HARNESS_DB, CALL_JOURNAL_DB], ids=["record", "journal"])
def test_a_database_with_tables_but_no_version_is_refused(
    tmp_path: Path, schema: SqliteSchema
) -> None:
    from meiva_harness.record_wire import call_journal_path, database_path, read_records
    from meiva_harness.tests.spec_fixture import AGENT

    home = tmp_path.resolve()
    path = (database_path if schema is MEIVA_HARNESS_DB else call_journal_path)(home, AGENT)
    path.parent.mkdir(parents=True)
    schema.ensure(path, darwin=False, timeout_s=1)
    with schema.write(path, darwin=False, timeout_s=1) as conn:
        _ = conn.execute("PRAGMA user_version = 0")
    with pytest.raises(SchemaVersionError, match="version 0, expected 1"):
        _ = read_records(_request(home))
