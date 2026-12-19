from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.runtime.meiva_harness.sqlite_checkpoint import (
    CheckpointRow,
    InvalidMeivaHarnessCheckpointError,
    ensure_meiva_harness_checkpoint_schema,
    read_meiva_harness_checkpoint,
)
from base.db.sqlite.write import read_transaction, write_transaction

_THREAD = "42"


def _checkpoint(
    identity: str,
    parent: str | None = None,
    *,
    versions: dict[str, str | int] | None = None,
) -> CheckpointRow:
    return CheckpointRow(
        _THREAD,
        "",
        identity,
        parent,
        None,
        json.dumps(
            {
                "v": 4,
                "id": identity,
                "ts": "2026-12-13T00:00:00+00:00",
                "channel_versions": versions or {},
                "versions_seen": {},
                "channel_values": {},
            }
        ),
        "{}",
    )


def test_missing_checkpoint_blob_fails_strict_read(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_meiva_harness_checkpoint_schema(conn)
        _ = conn.execute(
            "INSERT INTO meiva_harness_checkpoints VALUES (?,?,?,?,?,?,?)",
            _checkpoint("02", versions={"messages": "1"}),
        )
    with (
        read_transaction(database, timeout_s=1) as conn,
        pytest.raises(InvalidMeivaHarnessCheckpointError, match="required blob"),
    ):
        _ = read_meiva_harness_checkpoint(conn, thread_id=_THREAD)
