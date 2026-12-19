"""The Meiva Harness database records consumed inputs and checkpoint resolutions."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.db.sqlite.write import read_transaction, write_transaction
from services.meiva_harness.protocol import input_uuid
from services.meiva_harness.record import (
    ConsumedInput,
    consumed_input_keys,
    ensure_harness_schema,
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
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_harness_schema(conn)
        record_consumed_inputs(conn, (_record(first, 1),))
        record_consumed_inputs(conn, (_record(first, 1),))
    with read_transaction(database, timeout_s=1) as conn:
        assert consumed_input_keys(conn, (first, second)) == frozenset({first})
        assert consumed_input_keys(conn, ()) == frozenset()
        row = conn.execute(
            "SELECT input_uuid, inbox_id, input_key, checkpoint_id FROM consumed_inputs"
        ).fetchall()
        assert row == [(input_uuid(first), 1, first, "cp-1")]
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        record_consumed_inputs(conn, (_record(first, 1, checkpoint="cp-2"),))
    with read_transaction(database, timeout_s=1) as conn:
        row = conn.execute(
            "SELECT input_uuid, inbox_id, input_key, checkpoint_id FROM consumed_inputs"
        ).fetchall()
        assert row == [(input_uuid(first), 1, first, "cp-2")]
    with (
        write_transaction(database, darwin=False, timeout_s=1) as conn,
        pytest.raises(ValueError, match="different input"),
    ):
        record_consumed_inputs(conn, (_record(first, 2),))


def test_a_consumed_input_requires_a_write_transaction(tmp_path: Path) -> None:
    database = tmp_path / "meiva_harness.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_harness_schema(conn)
    with (
        read_transaction(database, timeout_s=1) as conn,
        pytest.raises(RuntimeError, match="write transaction"),
    ):
        record_consumed_inputs(conn, (_record("a" * 64, 1),))
