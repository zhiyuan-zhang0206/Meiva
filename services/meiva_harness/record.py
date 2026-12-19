"""The Meiva Harness record: ``meiva_harness.db`` schema and its read helpers.

The harness process owns and writes this database. The host opens it read-only to project
replies and model usage, and to check which inputs the record consumed.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from sqlite3 import Connection

from langchain_core.messages import BaseMessage
from langgraph.checkpoint.base import CheckpointTuple
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from agent.runtime.meiva_harness.checkpoint_messages import as_messages
from agent.runtime.meiva_harness.sqlite_checkpoint import (
    ensure_meiva_harness_checkpoint_schema,
    read_meiva_harness_checkpoint,
)
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.timeline import build_timeline_items
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.host.boundary.untyped import object_mapping, object_of, object_sequence
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_METADATA,
    CheckpointSeal,
    RowDisposition,
)
from services.meiva_harness.protocol import input_uuid

HARNESS_DB_FILENAME = "meiva_harness.db"

_CONSUMED_SCHEMA = """
CREATE TABLE IF NOT EXISTS consumed_inputs (
    input_uuid TEXT PRIMARY KEY,
    inbox_id INTEGER NOT NULL CHECK (inbox_id > 0),
    input_key TEXT NOT NULL UNIQUE,
    claimed_at TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    consumed_at TEXT NOT NULL
) STRICT
"""


class CheckpointReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    checkpoint_id: str = Field(min_length=1, max_length=256)
    inbox_id: int = Field(gt=0)


@dataclass(frozen=True, slots=True)
class ConsumedInput:
    inbox_id: int
    input_key: str
    claimed_at: datetime
    checkpoint_id: str
    consumed_at: datetime


def ensure_harness_schema(conn: Connection) -> None:
    ensure_meiva_harness_checkpoint_schema(conn)
    _ = conn.execute(_CONSUMED_SCHEMA)


def record_consumed_inputs(conn: Connection, records: Sequence[ConsumedInput]) -> None:
    query_only = object_of(conn.execute("PRAGMA query_only").fetchone)
    if query_only != (0,):
        raise RuntimeError("consumed inputs require a harness write transaction")
    _ = conn.execute(_CONSUMED_SCHEMA)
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


def read_harness_result(
    conn: Connection,
    *,
    session_id: str,
    provider_turn_id: str,
    evidence_ref: str,
    serde: CheckpointSerializer | None = None,
) -> tuple[CheckpointTuple, str | None]:
    """Validate the committed final checkpoint reference and return it with its reply."""
    reference = CheckpointReference.model_validate_json(evidence_ref)
    turn = _turn(provider_turn_id)
    checkpoint = read_meiva_harness_checkpoint(
        conn,
        thread_id=session_id,
        checkpoint_id=reference.checkpoint_id,
        serde=serde,
    )
    if checkpoint is None:
        raise ValueError("Meiva Harness reply checkpoint is missing")
    reply = _validated_reply(checkpoint, reference.inbox_id, turn)
    return checkpoint, reply


def read_harness_turn_messages(
    conn: Connection,
    *,
    session_id: str,
    provider_turn_id: str,
    evidence_ref: str,
) -> list[BaseMessage]:
    reference = CheckpointReference.model_validate_json(evidence_ref)
    turn = _turn(provider_turn_id)
    checkpoint = read_meiva_harness_checkpoint(
        conn,
        thread_id=session_id,
        checkpoint_id=reference.checkpoint_id,
    )
    if checkpoint is None:
        raise ValueError("Meiva Harness reply checkpoint is missing")
    _ = _validated_seal(checkpoint, reference.inbox_id, turn)
    values = object_mapping(checkpoint.checkpoint.get("channel_values"))
    raw_messages = values.get("messages")
    return [] if raw_messages is None else as_messages(raw_messages)


def find_final_checkpoint_for_key(
    conn: Connection, *, session_id: str, input_key: str
) -> tuple[CheckpointReference, int] | None:
    """The final checkpoint that consumed ``input_key``, when one exists."""
    wanted_uuid = input_uuid(input_key)
    consumed = object_of(
        conn.execute(
            "SELECT inbox_id FROM consumed_inputs WHERE input_uuid = ? AND input_key = ?",
            (wanted_uuid, input_key),
        ).fetchone
    )
    if consumed is None:
        return None
    match consumed:
        case (int() as inbox_id,):
            pass
        case _:
            raise ValueError("invalid consumed input row")
    return find_final_checkpoint(conn, session_id=session_id, inbox_id=inbox_id)


def find_final_checkpoint(
    conn: Connection, *, session_id: str, inbox_id: int
) -> tuple[CheckpointReference, int] | None:
    """The final checkpoint that consumed ``input_key`` for ``inbox_id``, when one exists."""
    rows = object_sequence(
        conn.execute(
            "SELECT checkpoint_id, metadata FROM meiva_harness_checkpoints "
            "WHERE thread_id = ? AND checkpoint_ns = '' ORDER BY checkpoint_id DESC",
            (session_id,),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (str() as checkpoint_id, str() as metadata):
                pass
            case _:
                raise ValueError("invalid harness checkpoint row")
        seal = _seal(metadata)
        if (
            seal is not None
            and seal.final
            and any(
                verdict.attempt.row_id == inbox_id and verdict.disposition is RowDisposition.CONSUME
                for verdict in seal.verdicts
            )
        ):
            _ = validate_final_seal(seal, inbox_id=inbox_id, turn=seal.turn)
            return CheckpointReference(checkpoint_id=checkpoint_id, inbox_id=inbox_id), seal.turn
    return None


_METADATA: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])


def _seal(metadata: str) -> CheckpointSeal | None:
    if MEIVA_HARNESS_CHECKPOINT_METADATA not in metadata:
        return None
    try:
        fields = _METADATA.validate_json(metadata)
        return CheckpointSeal.model_validate(fields[MEIVA_HARNESS_CHECKPOINT_METADATA])
    except (ValidationError, ValueError):
        return None


def stop_seal_interrupted(seal: CheckpointSeal) -> bool:
    """Whether a seal records a stopped interrupt or stall."""
    return any(
        receipt.state == "stopped" and receipt.request.kind in ("interrupt", "stall")
        for receipt in seal.stop_receipts
    )


def validate_final_seal(
    seal: CheckpointSeal,
    *,
    inbox_id: int,
    turn: int | None = None,
    allow_stopped: bool = False,
) -> CheckpointSeal:
    """Validate one final checkpoint seal as a completed turn proof.

    The shared check for ``read_harness_result``/``_verify_harness_result`` and
    ``find_final_checkpoint_for_key``: a final interrupted or stalled seal is a
    stopped turn, never a completed one unless the caller explicitly recovers it.
    """
    if not seal.final:
        raise ValueError("Meiva Harness reply checkpoint is not final")
    if turn is not None and seal.turn != turn:
        raise ValueError("Meiva Harness reply checkpoint belongs to a different turn")
    if not any(
        verdict.attempt.row_id == inbox_id and verdict.disposition is RowDisposition.CONSUME
        for verdict in seal.verdicts
    ):
        raise ValueError("Meiva Harness reply checkpoint does not settle the accepted chat")
    if not allow_stopped and stop_seal_interrupted(seal):
        raise ValueError("Meiva Harness reply checkpoint records an interrupted or stalled turn")
    return seal


def consumed_inputs_for_checkpoint(
    conn: Connection, checkpoint: CheckpointTuple
) -> tuple[tuple[str, int], ...]:
    """Every consumed ``(input_key, inbox_id)`` in a final checkpoint seal, in seal order."""
    return _consumed_entries(conn, _seal_from_checkpoint(checkpoint))


def _consumed_entries(conn: Connection, seal: CheckpointSeal) -> tuple[tuple[str, int], ...]:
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
            "SELECT inbox_id, input_key FROM consumed_inputs "
            "WHERE inbox_id IN (SELECT value FROM json_each(?))",
            (json.dumps(inbox_ids),),
        ).fetchall()
    )
    by_inbox: dict[int, str] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, str() as input_key):
                if inbox_id in by_inbox:
                    raise ValueError("checkpoint consumed the same inbox twice")
                by_inbox[inbox_id] = input_key
            case _:
                raise ValueError("malformed consumed input row")
    entries: list[tuple[str, int]] = []
    seen: set[str] = set()
    for verdict in seal.verdicts:
        if verdict.disposition is not RowDisposition.CONSUME:
            continue
        inbox_id = verdict.attempt.row_id
        key = by_inbox.get(inbox_id)
        if key is None:
            raise ValueError("checkpoint seal is missing its consumed input row")
        if key not in seen:
            entries.append((key, inbox_id))
            seen.add(key)
    return tuple(entries)


def recover_final_checkpoint_for_key(
    conn: Connection, *, session_id: str, input_key: str
) -> tuple[CheckpointReference, int, tuple[str, ...], bool] | None:
    """A final checkpoint consuming ``input_key``, including an interrupted or stalled seal."""
    wanted_uuid = input_uuid(input_key)
    consumed = object_of(
        conn.execute(
            "SELECT inbox_id FROM consumed_inputs WHERE input_uuid = ? AND input_key = ?",
            (wanted_uuid, input_key),
        ).fetchone
    )
    if consumed is None:
        return None
    match consumed:
        case (int() as inbox_id,):
            pass
        case _:
            raise ValueError("invalid consumed input row")
    rows = object_sequence(
        conn.execute(
            "SELECT checkpoint_id, metadata FROM meiva_harness_checkpoints "
            "WHERE thread_id = ? AND checkpoint_ns = '' ORDER BY checkpoint_id DESC",
            (session_id,),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (str() as checkpoint_id, str() as metadata):
                pass
            case _:
                raise ValueError("invalid harness checkpoint row")
        seal = _seal(metadata)
        if seal is None or not seal.final:
            continue
        if not any(
            verdict.attempt.row_id == inbox_id and verdict.disposition is RowDisposition.CONSUME
            for verdict in seal.verdicts
        ):
            continue
        _ = validate_final_seal(seal, inbox_id=inbox_id, turn=seal.turn, allow_stopped=True)
        entries = _consumed_entries(conn, seal)
        return (
            CheckpointReference(checkpoint_id=checkpoint_id, inbox_id=inbox_id),
            seal.turn,
            tuple(key for key, _inbox in entries),
            stop_seal_interrupted(seal),
        )
    return None


def _seal_from_checkpoint(checkpoint: CheckpointTuple) -> CheckpointSeal:
    metadata = object_mapping(checkpoint.metadata)
    raw = metadata.get(MEIVA_HARNESS_CHECKPOINT_METADATA)
    if raw is None:
        raise ValueError("Meiva Harness reply checkpoint has no seal")
    return CheckpointSeal.model_validate(raw)


def _turn(provider_turn_id: str) -> int:
    try:
        turn = int(provider_turn_id)
    except ValueError as exc:
        raise ValueError("harness provider turn id is not a turn number") from exc
    if turn < 1 or str(turn) != provider_turn_id:
        raise ValueError("harness provider turn id is not a positive turn number")
    return turn


def _validated_reply(checkpoint: CheckpointTuple | None, inbox_id: int, turn: int) -> str | None:
    if checkpoint is None:
        raise ValueError("Meiva Harness reply checkpoint is missing")
    _ = _validated_seal(checkpoint, inbox_id, turn)
    values = object_mapping(checkpoint.checkpoint["channel_values"])
    messages = as_messages(values["messages"])
    return _chat_reply(messages, inbox_id)


def _validated_seal(checkpoint: CheckpointTuple, inbox_id: int, turn: int) -> CheckpointSeal:
    return validate_final_seal(_seal_from_checkpoint(checkpoint), inbox_id=inbox_id, turn=turn)


def _chat_reply(messages: list[BaseMessage], inbox_id: int) -> str | None:
    items, _ = build_timeline_items(messages, inputs=TimestampPolicy.off())
    starts = [
        position
        for position, item in enumerate(items)
        if (item.kind == "inbound_chat" and item.inbound_id == inbox_id)
    ]
    if len(starts) != 1:
        raise ValueError(
            "Meiva Harness reply checkpoint does not contain an unambiguous chat boundary"
        )
    start = starts[0]
    end = next(
        (
            position
            for position in range(start + 1, len(items))
            if items[position].kind == "inbound_chat"
        ),
        len(items),
    )
    replies = [
        item.payload
        for item in items[start + 1 : end]
        if (
            item.kind == "agent_chat"
            and item.user_facing
            and not item.activity_pending
            and item.payload.strip()
        )
    ]
    return replies[-1] if replies else None


__all__ = [
    "HARNESS_DB_FILENAME",
    "CheckpointReference",
    "ConsumedInput",
    "consumed_input_keys",
    "consumed_inputs_for_checkpoint",
    "ensure_harness_schema",
    "find_final_checkpoint",
    "find_final_checkpoint_for_key",
    "read_harness_result",
    "read_harness_turn_messages",
    "record_consumed_inputs",
    "recover_final_checkpoint_for_key",
    "stop_seal_interrupted",
    "validate_final_seal",
]
