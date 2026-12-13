# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

import json
from dataclasses import dataclass
from hashlib import sha256
from sqlite3 import Connection, OperationalError
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from base.host.boundary.untyped import object_of


class NativeAbsenceProofError(ValueError): ...


class FrozenNativeAbsenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_snapshot: str = Field(min_length=1, max_length=256)
    thread_id: str = Field(min_length=1, max_length=256)
    source_inventory_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    absence_keys_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


_HEADER = TypeAdapter(tuple[str, str, str, int, int, str])
_KEY = TypeAdapter(tuple[str, str, str, int])


class FrozenNativeAbsenceLookup(Protocol):
    def contains(
        self, data: Connection, thread: str, namespace: str, channel: str, version: str
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class _FrozenNativeAbsences:
    ref: FrozenNativeAbsenceRef
    data: Connection
    proof: Connection

    def contains(
        self, data: Connection, thread: str, namespace: str, channel: str, version: str
    ) -> bool:
        if data is not self.data:
            raise NativeAbsenceProofError("Native absence evidence belongs to another snapshot")
        return self.ref.thread_id == thread and object_of(
            self.proof.execute(
                "SELECT 1 FROM native_absence_keys WHERE checkpoint_ns = ? "
                "AND channel = ? AND version = ?",
                (namespace, channel, version),
            ).fetchone
        ) == (1,)


def _require_read_snapshot(conn: Connection) -> None:
    if not conn.in_transaction or object_of(conn.execute("PRAGMA query_only").fetchone) != (1,):
        raise NativeAbsenceProofError("Native absence evidence requires read-only snapshots")


def verify_frozen_native_absences(
    data: Connection, proof: Connection, *, expected: FrozenNativeAbsenceRef
) -> FrozenNativeAbsenceLookup:
    _require_read_snapshot(data)
    _require_read_snapshot(proof)
    try:
        header = object_of(
            proof.execute(
                "SELECT source_snapshot, thread_id, source_tables_json, keys, "
                "references_omitting_blob, source_confirmed_sha256 FROM native_absence_receipt "
                "WHERE singleton = 1"
            ).fetchone
        )
        snapshot, thread, source, keys, references, claimed = _HEADER.validate_python(
            header, strict=True
        )
        observed = FrozenNativeAbsenceRef(
            source_snapshot=snapshot,
            thread_id=thread,
            source_inventory_sha256=sha256(source.encode()).hexdigest(),
            absence_keys_sha256=claimed,
        )
        if observed != expected:
            raise NativeAbsenceProofError("Native absence receipt differs from the expected cut")
        _verify_keys(data, proof, observed, keys, references)
    except (OperationalError, ValidationError) as exc:
        raise NativeAbsenceProofError("Native absence evidence cannot be read") from exc
    return _FrozenNativeAbsences(expected, data, proof)


def _verify_keys(
    data: Connection,
    proof: Connection,
    ref: FrozenNativeAbsenceRef,
    expected_keys: int,
    expected_references: int,
) -> None:
    cursor = proof.execute(
        "SELECT checkpoint_ns, channel, version, references_omitting_blob "
        "FROM native_absence_keys ORDER BY checkpoint_ns, channel, version"
    )
    digest = sha256(b"meiva-native-absence-v1\0")
    keys = references = 0
    while (raw := object_of(cursor.fetchone)) is not None:
        ns, channel, version, count = _KEY.validate_python(raw, strict=True)
        if count < 1 or _now_present(data, ref.thread_id, ns, channel, version):
            raise NativeAbsenceProofError("Native omission conflicts with a stored value")
        digest.update(
            json.dumps(
                (ns, channel, version, count), ensure_ascii=False, separators=(",", ":")
            ).encode()
        )
        digest.update(b"\n")
        keys += 1
        references += count
    if (
        keys != expected_keys
        or references != expected_references
        or digest.hexdigest() != ref.absence_keys_sha256
    ):
        raise NativeAbsenceProofError("Native absence keys differ from the expected cut")


def _now_present(data: Connection, thread: str, namespace: str, channel: str, version: str) -> bool:
    return (
        object_of(
            data.execute(
                "SELECT 1 FROM native_checkpoint_blobs WHERE thread_id = ? AND checkpoint_ns = ? "
                "AND channel = ? AND version = ?",
                (thread, namespace, channel, version),
            ).fetchone
        )
        is not None
    )
