import os
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol, override
from uuid import UUID

from base.agents.history.runtime_locators import RecordBodyBatch, RecordBodyLocator, anchor_digest
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.read import read_sealed_record_bodies
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness.claude.transcript.output_evidence import LocatorMiss, read_record_span
from base.lm.harness.session.evidence.record import json_object
from base.lm.harness.session.transcript.record_file import (
    RecordFile,
    RecordReadBudgetError,
    UnreadRows,
    extend_jsonl_anchor,
)

_SELECT_HEADER: Final = (
    "SELECT binding_id, agent_id, epoch, harness, session_id, binding_revision, "
    "placement_revision, record_revision, floor, sealed_end, seal_anchor, start_anchor "
    "FROM provider_record_bindings WHERE binding_id = ?"
)
_INSERT_HEADER: Final = (
    "INSERT INTO provider_record_bindings (binding_id, agent_id, epoch, harness, session_id, "
    "binding_revision, placement_revision, record_revision, floor, sealed_end, seal_anchor, "
    "start_anchor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
)
_SELECT_IDS: Final = "SELECT binding_id FROM provider_record_bindings ORDER BY binding_id"
_SELECT_LOCATORS: Final = (
    'SELECT seq, source_key, start, "end", block, anchor FROM provider_record_locators '
    "WHERE binding_id = ? ORDER BY start, seq"
)
_INSERT_LOCATOR: Final = (
    'INSERT INTO provider_record_locators (binding_id, seq, source_key, start, "end", block, anchor) '
    "VALUES (?,?,?,?,?,?,?)"
)
_ANCHOR: Final = re.compile(r"[0-9a-f]{64}")
_SAVEPOINT: Final = "provider_record_binding"
_SCHEMA: Final = (
    """
CREATE TABLE IF NOT EXISTS provider_record_bindings (
    binding_id TEXT PRIMARY KEY,
    agent_id INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    harness TEXT NOT NULL CHECK (harness = 'claude_code'),
    session_id TEXT NOT NULL,
    binding_revision INTEGER NOT NULL,
    placement_revision INTEGER NOT NULL,
    record_revision TEXT NOT NULL,
    floor INTEGER NOT NULL,
    sealed_end INTEGER NOT NULL,
    seal_anchor TEXT NOT NULL,
    start_anchor TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS provider_record_locators (
    binding_id TEXT NOT NULL REFERENCES provider_record_bindings (binding_id),
    seq TEXT NOT NULL,
    source_key TEXT NOT NULL,
    start INTEGER NOT NULL,
    "end" INTEGER NOT NULL,
    block INTEGER NOT NULL,
    anchor TEXT NOT NULL,
    PRIMARY KEY (binding_id, seq),
    UNIQUE (binding_id, source_key)
)
""",
)


class SpanReader(Protocol):
    def __call__(
        self,
        claude_home: Path,
        workspace: Path,
        session: str,
        *,
        low: int,
        end: int,
        max_bytes: int,
    ) -> bytes | LocatorMiss: ...


class UnsupportedHarnessError(ValueError): ...


class BindingConflictError(ValueError): ...


@dataclass(frozen=True, slots=True)
class StoredBinding:
    batch: RecordBodyBatch
    start_anchor: str


@dataclass(frozen=True, slots=True)
class BindingFailure:
    reason: Literal[
        "unreadable",
        "over_budget",
        "truncated",
        "source_changed",
        "replaced",
        "wrong_record",
        "seal_anchor",
        "boundary",
        "anchor",
        "body",
    ]
    seq: str | None = None


@dataclass(frozen=True, slots=True)
class BindingCheck:
    failures: tuple[BindingFailure, ...]

    @property
    def ok(self) -> bool:
        return not self.failures


def ensure_binding_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA:
        _ = conn.execute(statement)


def import_record_binding(
    conn: sqlite3.Connection, batch: RecordBodyBatch, *, start_anchor: str
) -> bool:
    if batch.harness != "claude_code":
        raise UnsupportedHarnessError(f"No provider binding import exists for {batch.harness}")
    if _ANCHOR.fullmatch(start_anchor) is None:
        raise ValueError("start_anchor must be a lowercase sha256 hex digest")
    if not conn.in_transaction:
        raise ValueError("A provider binding import needs the caller's open write transaction")
    wanted = _canonical(batch, start_anchor)
    stored = read_record_binding(conn, batch.binding_id)
    if stored is not None:
        if stored != wanted:
            raise BindingConflictError(str(batch.binding_id))
        return True
    _ = conn.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        _insert(conn, wanted)
        _ = conn.execute(f"RELEASE {_SAVEPOINT}")
    except BaseException:
        if conn.in_transaction:
            try:
                _ = conn.execute(f"ROLLBACK TO {_SAVEPOINT}")
                _ = conn.execute(f"RELEASE {_SAVEPOINT}")
            except sqlite3.Error:
                conn.close()
                raise
        raise
    return False


def _canonical(batch: RecordBodyBatch, start_anchor: str) -> StoredBinding:
    rows = tuple(sorted(batch.locators, key=lambda row: (row.start, row.seq)))
    return StoredBinding(
        RecordBodyBatch.model_validate(batch.model_copy(update={"locators": rows}).model_dump()),
        start_anchor,
    )


def _insert(conn: sqlite3.Connection, binding: StoredBinding) -> None:
    batch = binding.batch
    binding_id = str(batch.binding_id)
    _ = conn.execute(
        _INSERT_HEADER,
        (
            binding_id,
            batch.agent_id,
            batch.epoch,
            batch.harness,
            batch.session_id,
            batch.binding_revision,
            batch.placement_revision,
            batch.record_revision,
            batch.floor,
            batch.sealed_end,
            batch.seal_anchor,
            binding.start_anchor,
        ),
    )
    _ = conn.executemany(
        _INSERT_LOCATOR,
        [
            (binding_id, row.seq, row.source_key, row.start, row.end, row.block, row.anchor)
            for row in batch.locators
        ],
    )


def read_record_binding(conn: sqlite3.Connection, binding_id: UUID) -> StoredBinding | None:
    header = object_of(conn.execute(_SELECT_HEADER, (str(binding_id),)).fetchone)
    if header is None:
        return None
    rows = object_sequence(conn.execute(_SELECT_LOCATORS, (str(binding_id),)).fetchall())
    return _stored(header, rows)


def list_record_binding_ids(conn: sqlite3.Connection) -> tuple[UUID, ...]:
    rows = object_sequence(conn.execute(_SELECT_IDS).fetchall())
    return tuple(UUID(_binding_id(row)) for row in rows)


def _binding_id(row: object) -> str:
    match row:
        case (str() as binding_id,):
            return binding_id
        case _:
            raise ValueError("Malformed provider binding id row")


def verify_record_binding(
    claude_home: Path,
    workspace: Path,
    binding: StoredBinding,
    *,
    max_bytes: int,
    read_span: SpanReader = read_record_span,
) -> BindingCheck:
    batch = binding.batch
    low = max(0, batch.floor - 1)
    data = read_span(
        claude_home, workspace, batch.session_id, low=low, end=batch.sealed_end, max_bytes=max_bytes
    )
    if isinstance(data, LocatorMiss):
        return BindingCheck((BindingFailure(data.reason),))
    if not data.endswith(b"\n") or (batch.floor and data[:1] != b"\n"):
        return BindingCheck((BindingFailure("boundary"),))
    failures: list[BindingFailure] = []
    if extend_jsonl_anchor(binding.start_anchor, data[batch.floor - low :]) != batch.seal_anchor:
        failures.append(BindingFailure("seal_anchor"))
    failures.extend(
        failure
        for locator in batch.locators
        if (failure := _locator_failure(data, low, locator)) is not None
    )
    if not failures:
        failures.extend(_body_failures(data, low, binding))
    return BindingCheck(tuple(failures))


class _Snapshot(RecordFile):
    def __init__(self, data: bytes, low: int) -> None:
        super().__init__(Path(os.devnull))
        self._data = data
        self._low = low

    @override
    def _sealed_bytes(self, low: int, end: int) -> bytes:
        return self._read(low, end)

    @override
    def _read(self, low: int, end: int) -> bytes:
        return self._data[max(low, self._low) - self._low : max(end, self._low) - self._low]

    @override
    def watch_signature(self) -> tuple[int, ...] | None:
        return (self._low, len(self._data))

    @override
    def size(self) -> int:
        return self._low + len(self._data)


def _body_failures(data: bytes, low: int, binding: StoredBinding) -> tuple[BindingFailure, ...]:
    batch = binding.batch
    try:
        items = read_sealed_record_bodies(
            _Snapshot(data, low),
            batch,
            start_anchor=binding.start_anchor,
            policy=ReplyPolicy(explicit_visibility=False, delivery_mode="naive"),
            render_tool=format_tool_use,
            load_sent=lambda _until, _wanted: {},
            unread=UnreadRows(),
        )
    except RecordReadBudgetError:
        return (BindingFailure("over_budget"),)
    return tuple(BindingFailure("body", row.seq) for row in batch.locators if row.seq not in items)


def _locator_failure(data: bytes, low: int, locator: RecordBodyLocator) -> BindingFailure | None:
    start, end = locator.start - low, locator.end - low
    if start < 0 or end > len(data):
        return BindingFailure("boundary", locator.seq)
    if (locator.start > 0 and data[start - 1 : start] != b"\n") or data[end - 1 : end] != b"\n":
        return BindingFailure("boundary", locator.seq)
    try:
        row = json_object(data[start:end])
    except (ValueError, RecursionError):
        return BindingFailure("anchor", locator.seq)
    if anchor_digest(row) != locator.anchor:
        return BindingFailure("anchor", locator.seq)
    return None


def _stored(header: object, rows: Iterable[object]) -> StoredBinding:
    match header:
        case (
            str() as binding_id,
            int() as agent_id,
            int() as epoch,
            str() as harness,
            str() as session_id,
            int() as binding_revision,
            int() as placement_revision,
            str() as record_revision,
            int() as floor,
            int() as sealed_end,
            str() as seal_anchor,
            str() as start_anchor,
        ):
            batch = RecordBodyBatch.model_validate(
                {
                    "wire_version": 1,
                    "agent_id": agent_id,
                    "epoch": epoch,
                    "harness": harness,
                    "session_id": session_id,
                    "binding_id": UUID(binding_id),
                    "binding_revision": binding_revision,
                    "placement_revision": placement_revision,
                    "record_revision": record_revision,
                    "floor": floor,
                    "sealed_end": sealed_end,
                    "seal_anchor": seal_anchor,
                    "locators": [_locator(row) for row in rows],
                }
            )
            return StoredBinding(batch, start_anchor)
        case _:
            raise ValueError("Malformed provider binding row")


def _locator(row: object) -> RecordBodyLocator:
    match row:
        case (
            str() as seq,
            str() as source_key,
            int() as start,
            int() as end,
            int() as block,
            str() as anchor,
        ):
            return RecordBodyLocator.model_validate(
                {
                    "seq": seq,
                    "source_key": source_key,
                    "start": start,
                    "end": end,
                    "block": block,
                    "anchor": anchor,
                }
            )
        case _:
            raise ValueError("Malformed provider locator row")
