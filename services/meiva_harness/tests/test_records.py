"""The Meiva Harness database records consumed inputs and checkpoint resolutions."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.api_contracts.harness.jsonl import input_uuid
from base.db.sqlite.schemas.meiva_harness import MEIVA_HARNESS_DB
from services.meiva_harness.record import (
    ConsumedInput,
    consumed_input_keys,
    record_consumed_inputs,
)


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
    from base.api_contracts.harness.jsonl import RecordRequest
    from services.meiva_harness.record_wire import database_path, read_records
    from services.meiva_harness.tests.spec_fixture import AGENT, THREAD

    home = tmp_path.resolve()
    database = database_path(home, AGENT)
    database.parent.mkdir(parents=True)
    MEIVA_HARNESS_DB.ensure(database, darwin=False, timeout_s=1)
    with MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=1) as conn:
        record_consumed_inputs(conn, (_record("first", 1),))
    batch = read_records(
        RecordRequest(
            version=2,
            type="read_records",
            agent=AGENT,
            thread_id=THREAD,
            host_home=home,
            input_keys=("first", "missing"),
            turn_refs=(),
        )
    )
    assert batch.turns == ()
    assert batch.consumed_without_final == ("first",)
    assert batch.missing_input_keys == ("missing",)
