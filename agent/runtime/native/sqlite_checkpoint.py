# meiva:link docs/history/2026-12-13/native-sqlite-checkpoint-import.md

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from sqlite3 import Connection, OperationalError
from typing import Annotated, NamedTuple

from langchain_core.runnables import RunnableConfig
from langgraph.channels.binop import _get_overwrite
from langgraph.checkpoint.base import (
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    DeltaChannelHistory,
    writes_sort_key,
)
from langgraph.checkpoint.postgres.base import BasePostgresSaver
from langgraph.checkpoint.serde.types import TASKS
from pydantic import (
    JsonValue,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)

from base.agents.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.delta_read_compat import (
    DELTA_COUNTERS_KEY,
    DeltaHistoryReader,
    fold_history,
    reconstruct_delta_messages,
)
from base.host.boundary.untyped import object_mapping, object_of, object_sequence

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS native_checkpoints (
        thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
        parent_checkpoint_id TEXT, type TEXT, checkpoint TEXT NOT NULL, metadata TEXT NOT NULL,
        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
    ) STRICT, WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS native_checkpoint_blobs (
        thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, channel TEXT NOT NULL,
        version TEXT NOT NULL, type TEXT NOT NULL, blob BLOB,
        PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
    ) STRICT, WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS native_checkpoint_writes (
        thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
        task_id TEXT NOT NULL, task_path TEXT NOT NULL, idx INTEGER NOT NULL,
        channel TEXT NOT NULL, type TEXT, blob BLOB NOT NULL,
        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
    ) STRICT, WITHOUT ROWID""",
)
_CHECKPOINT_ROWS = (
    "SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
    "FROM native_checkpoints"
)
_BLOB_ROWS = (
    "SELECT thread_id, checkpoint_ns, channel, version, type, blob FROM native_checkpoint_blobs"
)
_WRITE_ROWS = (
    "SELECT thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, blob "
    "FROM native_checkpoint_writes"
)
_JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
_SELECTED_BLOB = TypeAdapter(tuple[str, str, str | None, bytes | None])
_SELECTED_WRITE = TypeAdapter(tuple[str, str, str | None, bytes, str, int])
_OVERWRITE_RESULT = TypeAdapter(tuple[bool, object])


def _retain_fields(value: object, handler: ValidatorFunctionWrapHandler) -> object:
    _ = object_of(handler, value)
    return value


_CHECKPOINT: TypeAdapter[Checkpoint] = TypeAdapter(
    Annotated[Checkpoint, WrapValidator(_retain_fields)]
)
_METADATA: TypeAdapter[CheckpointMetadata] = TypeAdapter(
    Annotated[CheckpointMetadata, WrapValidator(_retain_fields)]
)


class CheckpointRow(NamedTuple):
    thread_id: str
    checkpoint_ns: str
    checkpoint_id: str
    parent_checkpoint_id: str | None
    type: str | None
    checkpoint: str
    metadata: str


_ROW = TypeAdapter(CheckpointRow)


class CheckpointBlobRow(NamedTuple):
    thread_id: str
    checkpoint_ns: str
    channel: str
    version: str
    type: str
    blob: bytes | None


class CheckpointWriteRow(NamedTuple):
    thread_id: str
    checkpoint_ns: str
    checkpoint_id: str
    task_id: str
    task_path: str
    idx: int
    channel: str
    type: str | None
    blob: bytes


_BLOB_ROW = TypeAdapter(CheckpointBlobRow)
_WRITE_ROW = TypeAdapter(CheckpointWriteRow)


class InvalidNativeCheckpointError(ValueError):
    def __init__(self, table: str, key: tuple[object, ...], detail: str) -> None:
        self.table = table
        self.key = key
        super().__init__(f"{table} {key!r}: {detail}")


def _require_transaction(conn: Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("native checkpoints require an owner transaction")


def _checkpoint_key(row: CheckpointRow) -> tuple[str, str, str]:
    return row.thread_id, row.checkpoint_ns, row.checkpoint_id


def _blob_key(row: CheckpointBlobRow) -> tuple[str, str, str, str]:
    return row.thread_id, row.checkpoint_ns, row.channel, row.version


def _write_key(row: CheckpointWriteRow) -> tuple[str, str, str, str, int]:
    return row.thread_id, row.checkpoint_ns, row.checkpoint_id, row.task_id, row.idx


def _row_map[Row: tuple[object, ...]](
    rows: Sequence[Row], key_of: Callable[[Row], tuple[object, ...]], *, table: str, thread_id: str
) -> dict[tuple[object, ...], Row]:
    by_key: dict[tuple[object, ...], Row] = {}
    for row in rows:
        key = key_of(row)
        if key[0] != thread_id:
            raise InvalidNativeCheckpointError(table, key, "row belongs to a different thread")
        if key in by_key:
            raise InvalidNativeCheckpointError(table, key, "duplicate source row")
        by_key[key] = row
    return by_key


def _check_parent_edges(
    stored: Mapping[tuple[object, ...], CheckpointRow],
    writes: Mapping[tuple[object, ...], CheckpointWriteRow],
) -> None:
    for key, row in stored.items():
        parent = row.parent_checkpoint_id
        if not row.checkpoint_id or (
            parent is not None and (parent >= row.checkpoint_id or (*key[:2], parent) not in stored)
        ):
            raise InvalidNativeCheckpointError(
                "checkpoints", key, f"invalid or missing parent {parent!r}"
            )
    for key in writes:
        if key[:3] not in stored:
            raise InvalidNativeCheckpointError("checkpoint_writes", key, "missing checkpoint")


def _store_rows(
    conn: Connection,
    thread_id: str,
    checkpoints: dict[tuple[object, ...], CheckpointRow],
    blobs: dict[tuple[object, ...], CheckpointBlobRow],
    writes: dict[tuple[object, ...], CheckpointWriteRow],
) -> None:
    stored = tuple(
        object_sequence(conn.execute(select + " WHERE thread_id = ?", (thread_id,)).fetchall())
        for select in (_CHECKPOINT_ROWS, _BLOB_ROWS, _WRITE_ROWS)
    )
    if any(stored):
        for existing, incoming, table in zip(
            stored,
            (checkpoints, blobs, writes),
            ("checkpoints", "checkpoint_blobs", "checkpoint_writes"),
            strict=True,
        ):
            if set(existing) != set(incoming.values()):
                raise InvalidNativeCheckpointError(
                    table, (thread_id,), "stored rows differ from frozen cut"
                )
        return

    _ = conn.executemany(
        "INSERT INTO native_checkpoints (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        checkpoints.values(),
    )
    _ = conn.executemany(
        "INSERT INTO native_checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        blobs.values(),
    )
    _ = conn.executemany(
        "INSERT INTO native_checkpoint_writes (thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, blob) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        writes.values(),
    )


def _verify_inventory_rows[Row: tuple[object, ...]](
    conn: Connection,
    select: str,
    adapter: TypeAdapter[Row],
    rows: Sequence[Row],
    key_of: Callable[[Row], tuple[object, ...]],
    *,
    table: str,
    thread_id: str,
) -> None:
    expected = _row_map(rows, key_of, table=table, thread_id=thread_id)
    try:
        stored = object_sequence(conn.execute(select).fetchall())
    except OperationalError as exc:
        raise InvalidNativeCheckpointError(table, (thread_id,), "cannot read stored rows") from exc
    for raw in stored:
        try:
            row = adapter.validate_python(raw, strict=True)
        except ValidationError as exc:
            raise InvalidNativeCheckpointError(
                table, (thread_id,), "invalid stored row shape"
            ) from exc
        key = key_of(row)
        if key[0] != thread_id:
            raise InvalidNativeCheckpointError(
                table, key, "stored row belongs to a different thread"
            )
        if key not in expected:
            raise InvalidNativeCheckpointError(table, key, "unexpected stored row")
        if expected.pop(key) != row:
            raise InvalidNativeCheckpointError(table, key, "stored row differs from frozen cut")
    if expected:
        raise InvalidNativeCheckpointError(table, next(iter(expected)), "missing stored row")


def verify_native_checkpoint_inventory(
    conn: Connection,
    *,
    thread_id: str,
    checkpoints: Sequence[CheckpointRow],
    blobs: Sequence[CheckpointBlobRow],
    writes: Sequence[CheckpointWriteRow],
) -> None:
    _require_transaction(conn)
    _verify_inventory_rows(
        conn,
        _CHECKPOINT_ROWS,
        _ROW,
        checkpoints,
        _checkpoint_key,
        table="checkpoints",
        thread_id=thread_id,
    )
    _verify_inventory_rows(
        conn,
        _BLOB_ROWS,
        _BLOB_ROW,
        blobs,
        _blob_key,
        table="checkpoint_blobs",
        thread_id=thread_id,
    )
    _verify_inventory_rows(
        conn,
        _WRITE_ROWS,
        _WRITE_ROW,
        writes,
        _write_key,
        table="checkpoint_writes",
        thread_id=thread_id,
    )


def _config(thread_id: str, checkpoint_ns: str, checkpoint_id: str | None) -> RunnableConfig:
    scope = {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns}
    if checkpoint_id is not None:
        scope["checkpoint_id"] = checkpoint_id
    return {"configurable": scope}


class _SQLiteCheckpointReader(BasePostgresSaver):
    def __init__(self, conn: Connection, serde: CheckpointSerializer | None) -> None:
        super().__init__(
            serde=serde
            or CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
        )
        self._conn = conn

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        scope = object_mapping(config.get("configurable", {}))
        thread_id = scope["thread_id"]
        namespace = scope.get("checkpoint_ns", "")
        checkpoint_id = scope.get("checkpoint_id")
        if (
            not isinstance(thread_id, str)
            or not isinstance(namespace, str)
            or (checkpoint_id is not None and not isinstance(checkpoint_id, str))
        ):
            raise TypeError("invalid native checkpoint key")
        if checkpoint_id is None:
            cursor = self._conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
                "FROM native_checkpoints WHERE thread_id = ? AND checkpoint_ns = ? "
                "ORDER BY checkpoint_id DESC LIMIT 1",
                (thread_id, namespace),
            )
        else:
            cursor = self._conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
                "FROM native_checkpoints WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                (thread_id, namespace, checkpoint_id),
            )
        raw = object_of(cursor.fetchone)
        if raw is None:
            return None
        row = _ROW.validate_python(raw, strict=True)
        try:
            return self._decode_checkpoint(row)
        except InvalidNativeCheckpointError:
            raise
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise InvalidNativeCheckpointError(
                "checkpoints", _checkpoint_key(row), str(exc)
            ) from exc

    def _decode_checkpoint(self, row: CheckpointRow) -> CheckpointTuple:
        key = _checkpoint_key(row)
        raw = _JSON_OBJECT.validate_json(row.checkpoint)
        metadata = _JSON_OBJECT.validate_json(row.metadata)
        fields = {
            **raw,
            "channel_values": raw.get("channel_values", {}),
            "updated_channels": raw.get("updated_channels"),
        }
        checkpoint = _CHECKPOINT.validate_python(fields, strict=True)
        if checkpoint["id"] != row.checkpoint_id:
            raise InvalidNativeCheckpointError(
                "checkpoints", key, "checkpoint JSON id differs from source key"
            )
        parent = row.parent_checkpoint_id
        if parent is not None and (
            parent >= row.checkpoint_id
            or self._conn.execute(
                "SELECT 1 FROM native_checkpoints WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                (*key[:2], parent),
            ).fetchone()
            is None
        ):
            raise InvalidNativeCheckpointError(
                "checkpoints", key, f"invalid or missing parent {parent!r}"
            )
        channel_values = self._channel_values(key[:2], checkpoint, metadata)
        if checkpoint["v"] < 4 and parent is not None:
            sends = [
                (tag.encode(), blob)
                for _, channel, tag, blob in self._writes((*key[:2], parent))
                if channel == TASKS
            ]
            self._migrate_pending_sends(sends, fields, channel_values)
        checkpoint["channel_values"].update(object_mapping(self._load_blobs(channel_values)))
        pending = [
            (task_id, channel, self.serde.loads_typed((tag, blob)))
            for task_id, channel, tag, blob in self._writes(key)
        ]
        return CheckpointTuple(
            _config(*key),
            checkpoint,
            _METADATA.validate_python(metadata),
            None if parent is None else _config(*key[:2], parent),
            pending,
        )

    def _channel_values(
        self, scope: tuple[str, ...], checkpoint: Checkpoint, metadata: Mapping[str, object]
    ) -> list[tuple[bytes, bytes, bytes]]:
        versions = {
            channel: str(version) for channel, version in checkpoint["channel_versions"].items()
        }
        rows = self._conn.execute(
            """SELECT v.key, v.value, b.type, b.blob
               FROM json_each(?) AS v
               LEFT JOIN native_checkpoint_blobs b ON b.thread_id = ? AND b.checkpoint_ns = ?
                 AND b.channel = v.key AND b.version = v.value""",
            (json.dumps(versions), *scope),
        )
        values: list[tuple[bytes, bytes, bytes]] = []
        counters = metadata.get(DELTA_COUNTERS_KEY)
        for raw in object_sequence(rows.fetchall()):
            channel, version, tag, blob = _SELECTED_BLOB.validate_python(raw, strict=True)
            if tag is not None and tag != "empty" and blob is not None:
                values.append((channel.encode(), tag.encode(), blob))
                continue
            inline = channel in checkpoint["channel_values"]
            delta = channel == "messages" and isinstance(counters, Mapping) and channel in counters
            if blob is None and (tag == "empty" or (tag is None and (inline or delta))):
                continue
            raise InvalidNativeCheckpointError(
                "checkpoint_blobs",
                (*scope, channel, version),
                "required blob is missing or malformed",
            )
        return values

    def _writes(self, key: tuple[str, str, str]) -> list[tuple[str, str, str, bytes]]:
        rows = self._conn.execute(
            """SELECT task_id, channel, type, blob, task_path, idx FROM native_checkpoint_writes
               WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?""",
            key,
        )
        writes: list[tuple[str, str, str, bytes, str, int]] = []
        for raw in object_sequence(rows.fetchall()):
            task, channel, tag, blob, path, index = _SELECTED_WRITE.validate_python(
                raw, strict=True
            )
            if tag is None:
                raise InvalidNativeCheckpointError(
                    "checkpoint_writes", (*key, task, index), "invalid typed write"
                )
            writes.append((task, channel, tag, blob, path, index))
        return [
            (task, channel, tag, blob)
            for task, channel, tag, blob, _, _ in sorted(
                writes, key=lambda row: writes_sort_key(row[4], row[0], row[5])
            )
        ]


def read_native_checkpoint(
    conn: Connection,
    *,
    thread_id: str,
    checkpoint_ns: str = "",
    checkpoint_id: str | None = None,
    serde: CheckpointSerializer | None = None,
) -> CheckpointTuple | None:
    _require_transaction(conn)
    reader = _SQLiteCheckpointReader(conn, serde)
    return _read_checkpoint(reader, _config(thread_id, checkpoint_ns, checkpoint_id))


def _read_checkpoint(
    reader: _SQLiteCheckpointReader, config: RunnableConfig
) -> CheckpointTuple | None:
    result = reader.get_tuple(config)
    if result is not None:
        _restore_checkpoint(reader, result)
    return result


def _restore_checkpoint(reader: DeltaHistoryReader, result: CheckpointTuple) -> None:
    try:
        _ = reconstruct_delta_messages(reader, result)
    except InvalidNativeCheckpointError:
        raise
    except (ValueError, RuntimeError, TypeError) as exc:
        scope = object_mapping(result.config.get("configurable", {}))
        raise InvalidNativeCheckpointError(
            "checkpoints",
            (scope["thread_id"], scope["checkpoint_ns"], result.checkpoint["id"]),
            str(exc),
        ) from exc


type _MessagesHistory = DeltaChannelHistory | Exception


class _ImportMessageReader:
    def __init__(self, entry: _MessagesHistory) -> None:
        self._entry = entry

    def get_delta_channel_history(self, **_: object) -> Mapping[str, DeltaChannelHistory]:
        if isinstance(self._entry, Exception):
            raise self._entry
        return {"messages": self._entry}


def _messages_for_children(
    checkpoint: CheckpointTuple, previous: _MessagesHistory
) -> _MessagesHistory:
    values = object_mapping(checkpoint.checkpoint["channel_values"])
    writes: list[tuple[str, str, object]] = [
        write for write in checkpoint.pending_writes or () if write[1] == "messages"
    ]
    if "messages" in values:
        history: DeltaChannelHistory = {"seed": values["messages"], "writes": writes}
    elif not writes:
        return previous
    elif isinstance(previous, Exception):
        if not any(_is_overwrite(value) for _, _, value in writes):
            return previous
        history = {"writes": writes}
    else:
        history = {**previous, "writes": writes}
    if not writes:
        return history
    try:
        return {"seed": fold_history(history), "writes": []}
    except (ValueError, RuntimeError, TypeError) as exc:
        return exc


def _is_overwrite(value: object) -> bool:
    return _OVERWRITE_RESULT.validate_python(object_of(_get_overwrite, value), strict=True)[0]


# meiva:link docs/history/2026-12-13/native-sqlite-checkpoint-import.md
def _verify_checkpoints(reader: _SQLiteCheckpointReader, rows: Sequence[CheckpointRow]) -> None:
    children = Counter(
        (row.checkpoint_ns, row.parent_checkpoint_id)
        for row in rows
        if row.parent_checkpoint_id is not None
    )
    parent_histories: dict[tuple[str, str], _MessagesHistory] = {}
    for row in sorted(rows, key=_checkpoint_key):
        key = (row.checkpoint_ns, row.checkpoint_id)
        previous: _MessagesHistory = {"writes": []}
        if row.parent_checkpoint_id is not None:
            parent = (row.checkpoint_ns, row.parent_checkpoint_id)
            children[parent] -= 1
            previous = (
                parent_histories[parent] if children[parent] else parent_histories.pop(parent)
            )
        result = reader.get_tuple(_config(*_checkpoint_key(row)))
        if result is None:
            raise InvalidNativeCheckpointError("checkpoints", _checkpoint_key(row), "missing row")
        _restore_checkpoint(_ImportMessageReader(previous), result)
        if children[key]:
            parent_histories[key] = _messages_for_children(result, previous)


def import_native_checkpoints(
    conn: Connection,
    *,
    thread_id: str,
    checkpoints: Sequence[CheckpointRow],
    blobs: Sequence[CheckpointBlobRow],
    writes: Sequence[CheckpointWriteRow],
    serde: CheckpointSerializer | None = None,
) -> None:
    _require_transaction(conn)
    by_checkpoint = _row_map(checkpoints, _checkpoint_key, table="checkpoints", thread_id=thread_id)
    by_blob = _row_map(blobs, _blob_key, table="checkpoint_blobs", thread_id=thread_id)
    by_write = _row_map(writes, _write_key, table="checkpoint_writes", thread_id=thread_id)
    _check_parent_edges(by_checkpoint, by_write)
    _ = conn.execute("SAVEPOINT native_checkpoint_import")
    try:
        for statement in _SCHEMA:
            _ = conn.execute(statement)
        _store_rows(conn, thread_id, by_checkpoint, by_blob, by_write)
        _verify_checkpoints(_SQLiteCheckpointReader(conn, serde), checkpoints)
        _ = conn.execute("RELEASE native_checkpoint_import")
    except BaseException:
        try:
            _ = conn.execute("ROLLBACK TO native_checkpoint_import")
            _ = conn.execute("RELEASE native_checkpoint_import")
        except BaseException:
            conn.close()
            raise
        raise
