from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    CheckpointRow,
    InvalidMeivaHarnessCheckpointError,
    read_meiva_harness_checkpoint,
)
from meiva_harness.storage.schema import MEIVA_HARNESS_DB

_THREAD = "42"


def _checkpoint(
    identity: str,
    parent: str | None = None,
    *,
    versions: dict[str, str | int] | None = None,
    version: int = 4,
) -> CheckpointRow:
    return CheckpointRow(
        _THREAD,
        "",
        identity,
        parent,
        None,
        json.dumps(
            {
                "v": version,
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
    database = tmp_path / "meiva_harness.db"
    MEIVA_HARNESS_DB.ensure(database, darwin=False, timeout_s=1)
    with MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=1) as conn:
        _ = conn.execute(
            "INSERT INTO meiva_harness_checkpoints VALUES (?,?,?,?,?,?,?)",
            _checkpoint("02", versions={"messages": "1"}),
        )
    with (
        MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn,
        pytest.raises(InvalidMeivaHarnessCheckpointError, match="required blob"),
    ):
        _ = read_meiva_harness_checkpoint(conn, thread_id=_THREAD)


def test_pre_version_4_checkpoint_fails_the_read(tmp_path: Path) -> None:
    database = tmp_path / "meiva_harness.db"
    MEIVA_HARNESS_DB.ensure(database, darwin=False, timeout_s=1)
    with MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=1) as conn:
        _ = conn.execute(
            "INSERT INTO meiva_harness_checkpoints VALUES (?,?,?,?,?,?,?)",
            _checkpoint("02", version=3),
        )
    with (
        MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn,
        pytest.raises(InvalidMeivaHarnessCheckpointError, match="predates version 4"),
    ):
        _ = read_meiva_harness_checkpoint(conn, thread_id=_THREAD)
