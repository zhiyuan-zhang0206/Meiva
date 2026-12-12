from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from re import fullmatch
from sqlite3 import Connection

from agent.runtime.native.sqlite_checkpoint import (
    CheckpointBlobRow,
    CheckpointRow,
    CheckpointWriteRow,
    import_native_checkpoints,
    read_native_checkpoint,
    verify_native_checkpoint_inventory,
)
from base.agents.history.checkpoint_serde import (
    READER_CHECKPOINT_MSGPACK_TYPES,
    is_retired_checkpoint_value,
    observed_checkpoint_types,
)
from scripts.data_plane_ops.authority_conversion.plan import RowRejections
from scripts.data_plane_ops.authority_conversion.references import Rejection
from scripts.data_plane_ops.authority_conversion.source import CutError, FrozenCut, Row

_NATIVE_TABLES = frozenset({"checkpoints", "checkpoint_blobs", "checkpoint_writes"})


@dataclass(slots=True)
class NativeImport:
    thread_id: str
    checkpoints: list[CheckpointRow] = field(default_factory=list)
    blobs: list[CheckpointBlobRow] = field(default_factory=list)
    writes: list[CheckpointWriteRow] = field(default_factory=list)
    source_digests: dict[str, list[str]] = field(
        default_factory=lambda: {table: [] for table in sorted(_NATIVE_TABLES)}
    )


def _bytea(value: str) -> bytes:
    if fullmatch(r"\\x(?:[0-9a-f]{2})*", value) is None:
        raise CutError("invalid frozen PostgreSQL bytea field")
    return bytes.fromhex(value[2:])


def _typed_bytes(value: str, tag: str | None) -> bytes:
    raw = _bytea(value)
    if (
        tag == "msgpack"
        and not is_retired_checkpoint_value(raw)
        and observed_checkpoint_types(raw) - READER_CHECKPOINT_MSGPACK_TYPES
    ):
        raise CutError("native checkpoint requires a type outside the built-in serializer")
    return raw


def _collect(target: NativeImport, row: Row) -> None:
    scope = (row.text("thread_id"), row.text("checkpoint_ns"))
    match row.table:
        case "checkpoints":
            target.checkpoints.append(
                CheckpointRow(
                    *scope,
                    row.text("checkpoint_id"),
                    row.nullable_text("parent_checkpoint_id"),
                    row.nullable_text("type"),
                    row.text("checkpoint"),
                    row.text("metadata"),
                )
            )
        case "checkpoint_blobs":
            blob = row.nullable_text("blob")
            tag = row.text("type")
            target.blobs.append(
                CheckpointBlobRow(
                    *scope,
                    row.text("channel"),
                    row.text("version"),
                    tag,
                    None if blob is None else _typed_bytes(blob, tag),
                )
            )
        case "checkpoint_writes":
            tag = row.nullable_text("type")
            target.writes.append(
                CheckpointWriteRow(
                    *scope,
                    row.text("checkpoint_id"),
                    row.text("task_id"),
                    row.text("task_path"),
                    row.integer("idx", minimum=-(1 << 31)),
                    row.text("channel"),
                    tag,
                    _typed_bytes(row.text("blob"), tag),
                )
            )
        case _:
            raise CutError("unknown native source table")
    target.source_digests[row.table].append(row.digest)


def prepare_native(cut: FrozenCut) -> tuple[dict[int, NativeImport], RowRejections]:
    if not cut.counts.keys() >= _NATIVE_TABLES:
        raise CutError("native staging requires a frozen inventory of all three checkpoint tables")
    by_agent = {
        row.agent_id: NativeImport(str(row.agent_id)) for row in cut.rows if row.table == "agents"
    }
    failures: RowRejections = defaultdict(dict)
    for row in sorted(cut.rows, key=lambda item: (item.table, item.key)):
        if row.table in _NATIVE_TABLES:
            try:
                _collect(by_agent[row.agent_id], row)
            except ValueError:
                failures[row.table][row.key] = Rejection("invalid_native_checkpoint_source")
    return by_agent, failures


def import_native(conn: Connection, native: NativeImport) -> None:
    import_native_checkpoints(
        conn,
        thread_id=native.thread_id,
        checkpoints=native.checkpoints,
        blobs=native.blobs,
        writes=native.writes,
    )


def verify_native_rows(conn: Connection, native: NativeImport) -> None:
    verify_native_checkpoint_inventory(
        conn,
        thread_id=native.thread_id,
        checkpoints=native.checkpoints,
        blobs=native.blobs,
        writes=native.writes,
    )


def read_native_leaves(conn: Connection, native: NativeImport) -> list[tuple[str, str]]:
    parents = {(row.checkpoint_ns, row.parent_checkpoint_id) for row in native.checkpoints}
    leaves: list[tuple[str, str]] = []
    for row in native.checkpoints:
        key = (row.checkpoint_ns, row.checkpoint_id)
        if key in parents:
            continue
        observed = read_native_checkpoint(
            conn,
            thread_id=native.thread_id,
            checkpoint_ns=row.checkpoint_ns,
            checkpoint_id=row.checkpoint_id,
        )
        if observed is None or observed.checkpoint["id"] != row.checkpoint_id:
            raise CutError(
                f"checkpoints {(native.thread_id, *key)}: cold read did not match the source"
            )
        leaves.append(key)
    return leaves
