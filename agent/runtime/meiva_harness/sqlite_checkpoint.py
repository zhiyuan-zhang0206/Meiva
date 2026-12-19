# meiva:link docs/history/2026-12-13/native-sqlite-checkpoint-import.md

from __future__ import annotations

import json
import random
from collections.abc import Mapping, Sequence
from sqlite3 import Connection
from typing import Annotated, NamedTuple, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_serializable_checkpoint_metadata,
    writes_sort_key,
)
from langgraph.checkpoint.serde.types import TASKS, _DeltaSnapshot
from pydantic import JsonValue, TypeAdapter, ValidatorFunctionWrapHandler, WrapValidator

from agent.runtime.meiva_harness.checkpoint_messages import (
    DELTA_COUNTERS_KEY,
    DeltaHistoryReader,
    reconstruct_delta_messages,
)
from agent.runtime.meiva_harness.checkpoint_messages import (
    as_messages as as_messages,
)
from base.agents.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of, object_sequence

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS meiva_harness_checkpoints (
        thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
        parent_checkpoint_id TEXT, type TEXT, checkpoint TEXT NOT NULL, metadata TEXT NOT NULL,
        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
    ) STRICT, WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS meiva_harness_checkpoint_blobs (
        thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, channel TEXT NOT NULL,
        version TEXT NOT NULL, type TEXT NOT NULL, blob BLOB,
        PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
    ) STRICT, WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS meiva_harness_checkpoint_writes (
        thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
        task_id TEXT NOT NULL, task_path TEXT NOT NULL, idx INTEGER NOT NULL,
        channel TEXT NOT NULL, type TEXT, blob BLOB NOT NULL,
        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
    ) STRICT, WITHOUT ROWID""",
)
_WRITE_STATEMENT = """INSERT INTO meiva_harness_checkpoint_writes
    (thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, blob)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT """
_INSERT_WRITES = _WRITE_STATEMENT + "DO NOTHING"
_UPSERT_WRITES = (
    _WRITE_STATEMENT
    + "DO UPDATE SET channel = excluded.channel, type = excluded.type, blob = excluded.blob"
)

_JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
_SELECTED_BLOB = TypeAdapter(tuple[str, str, str | None, bytes | None])
_SELECTED_WRITE = TypeAdapter(tuple[str, str, str | None, bytes, str, int])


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


class InvalidMeivaHarnessCheckpointError(ValueError):
    def __init__(self, table: str, key: tuple[object, ...], detail: str) -> None:
        self.table = table
        self.key = key
        super().__init__(f"{table} {key!r}: {detail}")


def _require_transaction(conn: Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("Meiva Harness checkpoints require a host transaction")


def _checkpoint_key(row: CheckpointRow) -> tuple[str, str, str]:
    return row.thread_id, row.checkpoint_ns, row.checkpoint_id


def _blob_key(row: CheckpointBlobRow) -> tuple[str, str, str, str]:
    return row.thread_id, row.checkpoint_ns, row.channel, row.version


def _config(thread_id: str, checkpoint_ns: str, checkpoint_id: str | None) -> RunnableConfig:
    scope = {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns}
    if checkpoint_id is not None:
        scope["checkpoint_id"] = checkpoint_id
    return {"configurable": scope}


def checkpoint_coordinates(config: RunnableConfig) -> tuple[str, str, str | None]:
    scope = object_mapping(config.get("configurable", {}))
    thread_id = scope.get("thread_id")
    namespace = scope.get("checkpoint_ns", "")
    checkpoint_id = scope.get("checkpoint_id")
    if (
        not isinstance(thread_id, str)
        or not thread_id
        or not isinstance(namespace, str)
        or (checkpoint_id is not None and (not isinstance(checkpoint_id, str) or not checkpoint_id))
    ):
        raise TypeError("invalid Meiva Harness checkpoint key")
    return thread_id, namespace, checkpoint_id


def _split_checkpoint_values(
    checkpoint: Checkpoint,
) -> tuple[dict[str, object], dict[str, object]]:
    inline: dict[str, object] = {}
    external: dict[str, object] = {}
    for channel, value in object_mapping(checkpoint["channel_values"]).items():
        if isinstance(value, _DeltaSnapshot):
            inline[channel] = True
        elif value is None or isinstance(value, str | int | float | bool):
            inline[channel] = value
            continue
        external[channel] = value
    return inline, external


def ensure_meiva_harness_checkpoint_schema(conn: Connection) -> None:
    _require_transaction(conn)
    for statement in _SCHEMA:
        _ = conn.execute(statement)


class MeivaHarnessCheckpointCodec(BaseCheckpointSaver[str]):
    """Blob/write serde helpers shared by the Meiva Harness SQLite checkpoint classes."""

    def _load_blobs(self, blob_values: list[tuple[bytes, bytes, bytes]]) -> dict[str, object]:
        return {
            k.decode(): self.serde.loads_typed((t.decode(), v))
            for k, t, v in blob_values
            if t.decode() != "empty"
        }

    def _dump_blobs(
        self,
        thread_id: str,
        checkpoint_ns: str,
        values: Mapping[str, object],
        versions: ChannelVersions,
    ) -> list[tuple[str, str, str, str, str, bytes | None]]:
        rows: list[tuple[str, str, str, str, str, bytes | None]] = []
        for k, ver in versions.items():
            kind, payload = self.serde.dumps_typed(values[k]) if k in values else ("empty", None)
            rows.append((thread_id, checkpoint_ns, k, str(ver), kind, payload))
        return rows

    def _dump_writes(
        self,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        task_id: str,
        task_path: str,
        writes: Sequence[tuple[str, object]],
    ) -> list[tuple[str, str, str, str, str, int, str, str, bytes]]:
        return [
            (
                thread_id,
                checkpoint_ns,
                checkpoint_id,
                task_id,
                task_path,
                WRITES_IDX_MAP.get(channel, idx),
                channel,
                *self.serde.dumps_typed(value),
            )
            for idx, (channel, value) in enumerate(writes)
        ]

    def _migrate_pending_sends(
        self,
        pending_sends: list[tuple[bytes, bytes]],
        checkpoint: dict[str, object],
        channel_values: list[tuple[bytes, bytes, bytes]],
    ) -> None:
        if not pending_sends:
            return
        enc, blob = self.serde.dumps_typed(
            [self.serde.loads_typed((c.decode(), b)) for c, b in pending_sends],
        )
        channel_values.append((TASKS.encode(), enc.encode(), blob))
        versions = checkpoint["channel_versions"]
        if not is_object_dict(versions):
            raise TypeError("checkpoint channel_versions must be a mapping")
        checked: dict[str, str | int | float] = {}
        for channel, version in versions.items():
            if not isinstance(version, str | int | float):
                raise TypeError("checkpoint channel_versions must map names to versions")
            checked[channel] = version
        checked[TASKS] = max(checked.values()) if checked else self.get_next_version(None, None)
        checkpoint["channel_versions"] = checked

    def get_next_version(self, current: str | None, channel: None) -> str:  # noqa: ARG002
        if current is None:
            current_v = 0
        elif isinstance(current, int):
            current_v = current
        else:
            current_v = int(current.split(".")[0])
        return f"{current_v + 1:032}.{random.random():016}"  # noqa: S311


class SQLiteCheckpointStore(MeivaHarnessCheckpointCodec):
    def __init__(
        self,
        conn: Connection,
        serde: CheckpointSerializer | None,
    ) -> None:
        super().__init__(
            serde=serde
            or CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
        )
        self._conn = conn

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        thread_id, namespace, checkpoint_id = checkpoint_coordinates(config)
        if checkpoint_id is None:
            cursor = self._conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
                "FROM meiva_harness_checkpoints WHERE thread_id = ? AND checkpoint_ns = ? "
                "ORDER BY checkpoint_id DESC LIMIT 1",
                (thread_id, namespace),
            )
        else:
            cursor = self._conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
                "FROM meiva_harness_checkpoints WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                (thread_id, namespace, checkpoint_id),
            )
        raw = object_of(cursor.fetchone)
        if raw is None:
            return None
        row = _ROW.validate_python(raw, strict=True)
        try:
            return self._decode_checkpoint(row)
        except InvalidMeivaHarnessCheckpointError:
            raise
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoints", _checkpoint_key(row), str(exc)
            ) from exc

    def write_checkpoint(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> tuple[RunnableConfig, bool]:
        _require_transaction(self._conn)
        thread, namespace, parent = checkpoint_coordinates(config)
        checkpoint_id = checkpoint["id"]
        key = (thread, namespace, checkpoint_id)
        if not checkpoint_id or (parent is not None and parent >= checkpoint_id):
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoints", key, f"invalid parent {parent!r}"
            )
        if parent is not None:
            self._require_checkpoint((thread, namespace, parent))
        inline, external = _split_checkpoint_values(checkpoint)
        versions = {
            channel: version
            for channel, version in new_versions.items()
            if channel in external or channel not in inline
        }
        for blob in self._dump_blobs(thread, namespace, external, versions):
            self._put_blob(CheckpointBlobRow(*blob))
        row = CheckpointRow(
            thread,
            namespace,
            checkpoint_id,
            parent,
            None,
            json.dumps({**checkpoint, "channel_values": inline}, sort_keys=True, allow_nan=False),
            json.dumps(
                get_serializable_checkpoint_metadata(config, metadata),
                sort_keys=True,
                allow_nan=False,
            ),
        )
        inserted = self._conn.execute(
            """INSERT INTO meiva_harness_checkpoints
               (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
            row,
        )
        if not inserted.rowcount:
            saved = object_of(
                self._conn.execute(
                    """SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata
                       FROM meiva_harness_checkpoints
                       WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?""",
                    key,
                ).fetchone
            )
            if saved != row:
                raise InvalidMeivaHarnessCheckpointError(
                    "checkpoints", key, "conflicting online replay"
                )
        return _config(*key), not bool(inserted.rowcount)

    def _put_blob(self, row: CheckpointBlobRow) -> None:
        inserted = self._conn.execute(
            """INSERT INTO meiva_harness_checkpoint_blobs
               (thread_id, checkpoint_ns, channel, version, type, blob)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
            row,
        )
        if not inserted.rowcount:
            key = _blob_key(row)
            saved = object_of(
                self._conn.execute(
                    """SELECT type, blob FROM meiva_harness_checkpoint_blobs
                       WHERE thread_id = ? AND checkpoint_ns = ? AND channel = ? AND version = ?""",
                    key,
                ).fetchone
            )
            if saved != (row.type, row.blob):
                raise InvalidMeivaHarnessCheckpointError(
                    "checkpoint_blobs", key, "conflicting channel version"
                )

    def has_checkpoint(self, key: tuple[str, str, str]) -> bool:
        return (
            self._conn.execute(
                """SELECT 1 FROM meiva_harness_checkpoints
                   WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?""",
                key,
            ).fetchone()
            is not None
        )

    def _require_checkpoint(self, key: tuple[str, str, str]) -> None:
        if not self.has_checkpoint(key):
            raise InvalidMeivaHarnessCheckpointError("checkpoints", key, "missing checkpoint")

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, object]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        _require_transaction(self._conn)
        thread, namespace, checkpoint_id = checkpoint_coordinates(config)
        if checkpoint_id is None:
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoint_writes", (thread, namespace, task_id), "missing checkpoint ID"
            )
        self._require_checkpoint((thread, namespace, checkpoint_id))
        _ = self._conn.executemany(
            _UPSERT_WRITES
            if all(channel in WRITES_IDX_MAP for channel, _ in writes)
            else _INSERT_WRITES,
            self._dump_writes(thread, namespace, checkpoint_id, task_id, task_path, writes),
        )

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
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoints", key, "checkpoint JSON id differs from source key"
            )
        parent = row.parent_checkpoint_id
        if parent is not None and (
            parent >= row.checkpoint_id
            or self._conn.execute(
                "SELECT 1 FROM meiva_harness_checkpoints WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                (*key[:2], parent),
            ).fetchone()
            is None
        ):
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoints", key, f"invalid or missing parent {parent!r}"
            )
        channel_values = self._channel_values(key[:2], checkpoint, metadata)
        if checkpoint["v"] < 4 and parent is not None:
            sends = [
                (tag.encode(), blob)
                for _, channel, tag, blob in self._writes((*key[:2], parent))
                if channel == TASKS
            ]
            self._migrate_pending_sends(sends, cast("dict[str, object]", fields), channel_values)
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
               LEFT JOIN meiva_harness_checkpoint_blobs b ON b.thread_id = ? AND b.checkpoint_ns = ?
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
            if blob is None and self._allows_absence(
                channel, tag, checkpoint["channel_values"], counters
            ):
                continue
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoint_blobs",
                (*scope, channel, version),
                "required blob is missing or malformed",
            )
        return values

    def _allows_absence(
        self,
        channel: str,
        tag: str | None,
        inline: Mapping[str, object],
        counters: object,
    ) -> bool:
        if tag is not None:
            return tag == "empty"
        return channel in inline or (
            channel == "messages" and isinstance(counters, Mapping) and channel in counters
        )

    def _writes(self, key: tuple[str, str, str]) -> list[tuple[str, str, str, bytes]]:
        rows = self._conn.execute(
            """SELECT task_id, channel, type, blob, task_path, idx FROM meiva_harness_checkpoint_writes
               WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?""",
            key,
        )
        writes: list[tuple[str, str, str, bytes, str, int]] = []
        for raw in object_sequence(rows.fetchall()):
            task, channel, tag, blob, path, index = _SELECTED_WRITE.validate_python(
                raw, strict=True
            )
            if tag is None:
                raise InvalidMeivaHarnessCheckpointError(
                    "checkpoint_writes", (*key, task, index), "invalid typed write"
                )
            writes.append((task, channel, tag, blob, path, index))
        return [
            (task, channel, tag, blob)
            for task, channel, tag, blob, _, _ in sorted(
                writes, key=lambda row: writes_sort_key(row[4], row[0], row[5])
            )
        ]


def read_meiva_harness_checkpoint(
    conn: Connection,
    *,
    thread_id: str,
    checkpoint_ns: str = "",
    checkpoint_id: str | None = None,
    serde: CheckpointSerializer | None = None,
) -> CheckpointTuple | None:
    _require_transaction(conn)
    reader = SQLiteCheckpointStore(conn, serde)
    return _read_checkpoint(reader, _config(thread_id, checkpoint_ns, checkpoint_id))


def _read_checkpoint(
    reader: SQLiteCheckpointStore, config: RunnableConfig
) -> CheckpointTuple | None:
    result = reader.get_tuple(config)
    if result is not None:
        _restore_checkpoint(reader, result)
    return result


def _restore_checkpoint(reader: DeltaHistoryReader, result: CheckpointTuple) -> None:
    try:
        _ = reconstruct_delta_messages(reader, result)
    except InvalidMeivaHarnessCheckpointError:
        raise
    except (ValueError, RuntimeError, TypeError) as exc:
        scope = object_mapping(result.config.get("configurable", {}))
        raise InvalidMeivaHarnessCheckpointError(
            "checkpoints",
            (scope["thread_id"], scope["checkpoint_ns"], result.checkpoint["id"]),
            str(exc),
        ) from exc
