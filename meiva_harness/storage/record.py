"""The Meiva Harness record readers and consumed input writes.

The harness process owns this database. Its CLI serves normalized evidence to the host.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from sqlite3 import Connection

from langgraph.checkpoint.base import CheckpointTuple

from base.api_contracts.harness.arp.jsonl import input_uuid
from base.host.boundary.untyped import object_mapping, object_of, object_sequence
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_METADATA,
    CheckpointSeal,
    RowDisposition,
)

HARNESS_DB_FILENAME = "meiva_harness.db"


@dataclass(frozen=True, slots=True)
class ConsumedInput:
    inbox_id: int
    input_key: str
    claimed_at: datetime
    checkpoint_id: str
    consumed_at: datetime


def record_consumed_inputs(conn: Connection, records: Sequence[ConsumedInput]) -> None:
    query_only = object_of(conn.execute("PRAGMA query_only").fetchone)
    if query_only != (0,):
        raise RuntimeError("consumed inputs require a harness write transaction")
    for record in records:
        derived_uuid = input_uuid(record.input_key)
        stored = object_of(
            conn.execute(
                "SELECT inbox_id, input_key, claimed_at, checkpoint_id, consumed_at "
                "FROM consumed_inputs WHERE input_uuid = ?",
                (derived_uuid,),
            ).fetchone
        )
        if stored is not None:
            match stored:
                case (
                    int() as inbox_id,
                    str() as input_key,
                    str() as claimed_at,
                    str() as checkpoint_id,
                    str(),
                ):
                    pass
                case _:
                    raise ValueError("malformed consumed input row")
            if (inbox_id, input_key, claimed_at) != (
                record.inbox_id,
                record.input_key,
                record.claimed_at.isoformat(),
            ):
                raise ValueError("consumed input uuid names a different input")
            if checkpoint_id == record.checkpoint_id:
                continue
            _ = conn.execute(
                "UPDATE consumed_inputs SET checkpoint_id = ?, consumed_at = ? "
                "WHERE input_uuid = ?",
                (
                    record.checkpoint_id,
                    record.consumed_at.astimezone(UTC).isoformat(timespec="microseconds"),
                    derived_uuid,
                ),
            )
            continue
        _ = conn.execute(
            "INSERT INTO consumed_inputs "
            "(input_uuid, inbox_id, input_key, claimed_at, checkpoint_id, consumed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                derived_uuid,
                record.inbox_id,
                record.input_key,
                record.claimed_at.isoformat(),
                record.checkpoint_id,
                record.consumed_at.astimezone(UTC).isoformat(timespec="microseconds"),
            ),
        )


def consumed_input_keys(conn: Connection, keys: Sequence[str]) -> frozenset[str]:
    """The subset of ``keys`` whose deterministic input uuid the record marks consumed."""
    if not keys:
        return frozenset()
    by_uuid = {input_uuid(key): key for key in keys}
    rows = object_sequence(
        conn.execute(
            "SELECT input_uuid FROM consumed_inputs "
            "WHERE input_uuid IN (SELECT value FROM json_each(?))",
            (json.dumps(tuple(by_uuid)),),
        ).fetchall()
    )
    consumed = {_text(row) for row in rows}
    return frozenset(key for uuid, key in by_uuid.items() if uuid in consumed)


def _text(row: object) -> str:
    match row:
        case (str() as value,):
            return value
        case _:
            raise ValueError("malformed consumed input row")


def stop_seal_interrupted(seal: CheckpointSeal) -> bool:
    """Whether a seal records a stopped interrupt or stall."""
    return any(
        receipt.state == "stopped" and receipt.request.kind in ("interrupt", "stall")
        for receipt in seal.stop_receipts
    )


def consumed_inputs_for_checkpoint(
    conn: Connection, checkpoint: CheckpointTuple
) -> tuple[tuple[str, int], ...]:
    """Every consumed ``(input_key, inbox_id)`` in a final checkpoint seal, in seal order."""
    return _consumed_entries(conn, _seal_from_checkpoint(checkpoint), checkpoint.checkpoint["id"])


def _consumed_entries(
    conn: Connection, seal: CheckpointSeal, checkpoint_id: str
) -> tuple[tuple[str, int], ...]:
    inbox_ids = sorted(
        {
            verdict.attempt.row_id
            for verdict in seal.verdicts
            if verdict.disposition is RowDisposition.CONSUME
        }
    )
    if not inbox_ids:
        return ()
    rows = object_sequence(
        conn.execute(
            "SELECT inbox_id, input_key, input_uuid, claimed_at FROM consumed_inputs "
            "WHERE checkpoint_id = ? AND inbox_id IN (SELECT value FROM json_each(?))",
            (checkpoint_id, json.dumps(inbox_ids)),
        ).fetchall()
    )
    by_inbox: dict[int, tuple[str, str]] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, str() as input_key, str() as uuid, str() as claimed_at):
                if uuid != input_uuid(input_key):
                    raise ValueError("Consumed input uuid differs from its key")
                if inbox_id in by_inbox:
                    raise ValueError("checkpoint consumed the same inbox twice")
                by_inbox[inbox_id] = (input_key, claimed_at)
            case _:
                raise ValueError("malformed consumed input row")
    entries: list[tuple[str, int]] = []
    seen: set[str] = set()
    for verdict in seal.verdicts:
        if verdict.disposition is not RowDisposition.CONSUME:
            continue
        inbox_id = verdict.attempt.row_id
        row = by_inbox.get(inbox_id)
        if row is None:
            raise ValueError("checkpoint seal is missing its consumed input row")
        key, claimed_at = row
        if datetime.fromisoformat(claimed_at) != verdict.attempt.claimed_at:
            raise ValueError("Consumed input claim differs from its final checkpoint")
        if key not in seen:
            entries.append((key, inbox_id))
            seen.add(key)
    return tuple(entries)


def _seal_from_checkpoint(checkpoint: CheckpointTuple) -> CheckpointSeal:
    metadata = object_mapping(checkpoint.metadata)
    raw = metadata.get(MEIVA_HARNESS_CHECKPOINT_METADATA)
    if raw is None:
        raise ValueError("Meiva Harness reply checkpoint has no seal")
    return CheckpointSeal.model_validate(raw)
