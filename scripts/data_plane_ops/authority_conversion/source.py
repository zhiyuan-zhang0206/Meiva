from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

type RowKey = tuple[int | str, ...]

_KEYS: dict[str, tuple[str, ...]] = {
    "agents": ("id",),
    "agent_publications": ("id",),
    "agent_publication_seen": ("agent_id",),
    "checkpoints": ("thread_id", "checkpoint_ns", "checkpoint_id"),
    "checkpoint_blobs": ("thread_id", "checkpoint_ns", "channel", "version"),
    "checkpoint_writes": ("thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "idx"),
    "runtime_record_bindings": ("binding_id",),
    "runtime_source_watermarks": ("binding_id", "source_kind"),
    "agent_runtime_events": ("agent_id", "seq"),
}

_REQUIRED_TABLES = _KEYS.keys() - {"runtime_source_watermarks", "checkpoint_blobs"}

_OBJECT = TypeAdapter(dict[str, JsonValue])
_BIGINT_MAX = (1 << 63) - 1


class CutError(ValueError):
    pass


@dataclass(frozen=True)
class Row:
    table: str
    key: RowKey
    values: dict[str, JsonValue]
    digest: str

    @property
    def agent_id(self) -> int:
        if self.table == "agents":
            return self.integer("id", minimum=1)
        if self.table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            thread = self.text("thread_id")
            if thread.isascii() and thread.isdecimal() and not thread.startswith("0"):
                return int(thread)
            raise CutError(f"{self.table} {self.key}: invalid legacy thread_id")
        return self.integer("agent_id", minimum=1)

    def value(self, column: str) -> JsonValue:
        if column not in self.values:
            raise CutError(f"{self.table} {self.key}: missing {column}")
        return self.values[column]

    def integer(self, column: str, *, minimum: int) -> int:
        value = self.value(column)
        if type(value) is not int or not minimum <= value <= _BIGINT_MAX:
            raise CutError(f"{self.table} {self.key}: invalid {column}")
        return value

    def text(self, column: str) -> str:
        value = self.value(column)
        if not isinstance(value, str):
            raise CutError(f"{self.table} {self.key}: invalid {column}")
        return value

    def nullable_text(self, column: str) -> str | None:
        return None if self.value(column) is None else self.text(column)


@dataclass(frozen=True)
class FrozenCut:
    source_namespace: UUID
    snapshot: str
    sha256: str
    counts: dict[str, int]
    rows: tuple[Row, ...]


def _unique_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    document: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in document:
            raise CutError(f"duplicate JSON key {key!r}")
        document[key] = value
    return document


def _reject_constant(value: str) -> JsonValue:
    raise CutError(f"invalid JSON constant {value}")


def decode_json_object(raw: bytes) -> dict[str, JsonValue]:
    return _OBJECT.validate_python(
        json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant
        ),
        strict=True,
    )


def _row(raw: bytes) -> Row:
    document = decode_json_object(raw)
    table = document.get("table")
    values = document.get("row")
    if (
        set(document) != {"table", "row"}
        or not isinstance(table, str)
        or table not in _KEYS
        or not isinstance(values, dict)
    ):
        raise CutError("expected a row from a supported source table")
    parsed = Row(table, (), values, sha256(raw).hexdigest())
    fields: list[int | str] = []
    for column in _KEYS[table]:
        if column == "idx":
            value = parsed.value(column)
            if type(value) is not int:
                raise CutError(f"{table}: invalid row key column {column}")
            fields.append(value)
        elif table == "agent_publications":
            fields.append(parsed.integer(column, minimum=-(1 << 63)))
        elif column in ("id", "agent_id", "seq"):
            fields.append(parsed.integer(column, minimum=1))
        elif column == "binding_id":
            fields.append(str(UUID(parsed.text(column))))
        else:
            fields.append(parsed.text(column))
    return Row(table, tuple(fields), values, parsed.digest)


def _header(raw: bytes) -> tuple[UUID, str, dict[str, int]]:
    header = decode_json_object(raw)
    snapshot = header.get("snapshot")
    namespace = header.get("source_namespace")
    counts = header.get("counts")
    if (
        set(header) != {"version", "source_namespace", "snapshot", "counts"}
        or type(header["version"]) is not int
        or header["version"] != 1
        or not isinstance(namespace, str)
        or not isinstance(snapshot, str)
        or not snapshot.strip()
        or not isinstance(counts, dict)
        or not _REQUIRED_TABLES <= counts.keys() <= _KEYS.keys()
    ):
        raise CutError("invalid version 1 source header or missing table inventory")
    inventory: dict[str, int] = {}
    for table, count in counts.items():
        if type(count) is not int or count < 0:
            raise CutError(f"{table}: invalid source count")
        inventory[table] = count
    return UUID(namespace), snapshot, inventory


def read_cut(content: bytes, *, expected_sha256: str) -> FrozenCut:
    digest = sha256(content).hexdigest()
    if digest != expected_sha256:
        raise CutError("frozen source SHA-256 mismatch")
    lines = content.splitlines()
    if not lines:
        raise CutError("empty frozen source")
    namespace, snapshot, inventory = _header(lines[0])
    rows = tuple(_row(line) for line in lines[1:])
    actual_counts = Counter(row.table for row in rows)
    for table, count in inventory.items():
        if actual_counts[table] != count:
            raise CutError(f"{table}: source count {count}, found {actual_counts[table]}")
    return FrozenCut(namespace, snapshot, digest, inventory, rows)
