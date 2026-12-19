from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage

from agent.runtime.native.frozen_absences import FrozenNativeAbsenceRef, NativeAbsenceProofError
from agent.runtime.native.sqlite_checkpoint import (
    CheckpointBlobRow,
    CheckpointRow,
    InvalidNativeCheckpointError,
    ensure_native_checkpoint_schema,
    read_frozen_native_checkpoint,
    read_native_checkpoint,
)
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.db.sqlite.write import read_transaction, write_transaction

_THREAD = "42"


def _checkpoint(
    identity: str,
    parent: str | None = None,
    *,
    namespace: str = "",
    v: int = 4,
    metadata: str = "{}",
    versions: dict[str, str | int] | None = None,
) -> CheckpointRow:
    return CheckpointRow(
        _THREAD,
        namespace,
        identity,
        parent,
        None,
        json.dumps(
            {
                "v": v,
                "id": identity,
                "ts": "2026-12-13T00:00:00+00:00",
                "channel_versions": versions or {},
                "versions_seen": {},
                "channel_values": {"inline": "preserved"}
                if versions and "inline" in versions
                else {},
            }
        ),
        metadata,
    )


def _blob(channel: str, version: str, value: object) -> CheckpointBlobRow:
    tag, blob = CheckpointSerializer(allowed_msgpack_modules=None).dumps_typed(value)
    return CheckpointBlobRow(_THREAD, "", channel, version, tag, blob)


def _recorded_absence(path: Path) -> FrozenNativeAbsenceRef:
    snapshot = "frozen-cut"
    source = '{"native_source":"fixture receipt"}'
    key_digest = sha256(b'meiva-native-absence-v1\0["","legacy_missing","1",2]\n').hexdigest()
    with write_transaction(path, darwin=False, timeout_s=1) as proof:
        _ = proof.execute(
            """CREATE TABLE native_absence_receipt (
                singleton INTEGER PRIMARY KEY, source_snapshot TEXT, thread_id TEXT,
                source_tables_json TEXT, keys INTEGER, references_omitting_blob INTEGER,
                source_confirmed_sha256 TEXT
            ) STRICT"""
        )
        _ = proof.execute(
            """CREATE TABLE native_absence_keys (
                checkpoint_ns TEXT, channel TEXT, version TEXT, references_omitting_blob INTEGER,
                PRIMARY KEY(checkpoint_ns, channel, version)
            ) STRICT, WITHOUT ROWID"""
        )
        _ = proof.execute(
            "INSERT INTO native_absence_receipt VALUES (1, ?, ?, ?, 1, 2, ?)",
            (snapshot, _THREAD, source, key_digest),
        )
        _ = proof.execute("INSERT INTO native_absence_keys VALUES ('', 'legacy_missing', '1', 2)")
    return FrozenNativeAbsenceRef(
        source_snapshot=snapshot,
        thread_id=_THREAD,
        source_inventory_sha256=sha256(source.encode()).hexdigest(),
        absence_keys_sha256=key_digest,
    )


@pytest.mark.parametrize(
    "failure", ["none", "other_version", "proof_changed", "source_changed", "now_present", "parent"]
)
def test_frozen_absences_require_exact_read_only_evidence(tmp_path: Path, failure: str) -> None:
    data_path = tmp_path / "agent.db"
    proof_path = tmp_path / "proof.db"
    expected = _recorded_absence(proof_path)
    message = HumanMessage(content="message", id="from-old-checkpoint")
    with write_transaction(data_path, darwin=False, timeout_s=1) as data:
        ensure_native_checkpoint_schema(data)
        version = "2" if failure == "other_version" else "1"
        checkpoint = _checkpoint(
            "02",
            "01" if failure == "parent" else None,
            versions={"messages": "1", "legacy_missing": version},
        )
        _ = data.execute("INSERT INTO native_checkpoints VALUES (?,?,?,?,?,?,?)", checkpoint)
        _ = data.execute(
            "INSERT INTO native_checkpoint_blobs VALUES (?,?,?,?,?,?)",
            _blob("messages", "1", [message]),
        )
        if failure == "now_present":
            _ = data.execute(
                "INSERT INTO native_checkpoint_blobs VALUES (?,?,?,?,?,?)",
                CheckpointBlobRow(_THREAD, "", "legacy_missing", "1", "empty", None),
            )
    if failure in {"proof_changed", "source_changed"}:
        with write_transaction(proof_path, darwin=False, timeout_s=1) as proof:
            if failure == "proof_changed":
                _ = proof.execute("UPDATE native_absence_keys SET references_omitting_blob = 3")
            else:
                _ = proof.execute("UPDATE native_absence_receipt SET source_tables_json = '{}'")

    with (
        read_transaction(data_path, timeout_s=1) as data,
        read_transaction(proof_path, timeout_s=1) as proof,
    ):
        if failure == "none":
            with pytest.raises(InvalidNativeCheckpointError, match="required blob"):
                _ = read_native_checkpoint(data, thread_id=_THREAD)
            restored = read_frozen_native_checkpoint(data, proof, expected=expected)
            assert restored is not None and restored.checkpoint["channel_values"] == {
                "messages": [message]
            }
            assert data.execute("SELECT count() FROM native_checkpoint_blobs").fetchone() == (1,)
        elif failure in {"proof_changed", "source_changed", "now_present"}:
            with pytest.raises(NativeAbsenceProofError, match=r"differ|conflicts"):
                _ = read_frozen_native_checkpoint(data, proof, expected=expected)
        else:
            with pytest.raises(InvalidNativeCheckpointError, match=r"required blob|missing parent"):
                _ = read_frozen_native_checkpoint(data, proof, expected=expected)
