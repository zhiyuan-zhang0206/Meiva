"""Local outbox and uncertain-send markers for one Bridge binding generation."""

from collections.abc import Generator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import ClassVar

from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBinding,
    BridgeEvent,
    BridgePayload,
    BridgeProjectionReset,
)
from base.api_contracts.harness.arp.events import InputInContext
from base.db.sqlite.schema import SqliteSchema
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.storage.schemas.bridge import BRIDGE_DB

_TIMEOUT = 2.0


@dataclass(frozen=True, slots=True)
class Checkpoint:
    offset: int
    file_id: str
    anchor: str
    seq: int
    status: str
    usage_offset: int = 0


@dataclass(frozen=True, slots=True)
class NativeOpening:
    native_key: str
    turn_id: str


@dataclass(frozen=True, slots=True)
class BridgeState:
    database: Path
    binding: BridgeBinding
    darwin: bool
    schema: ClassVar[SqliteSchema] = BRIDGE_DB

    def _read(self) -> AbstractContextManager[Connection]:
        return self.schema.read(self.database, timeout_s=_TIMEOUT)

    def _write(self) -> AbstractContextManager[Connection]:
        return self.schema.write(self.database, darwin=self.darwin, timeout_s=_TIMEOUT)

    def checkpoint(self) -> Checkpoint:
        with self._read() as conn:
            row = object_of(
                conn.execute(
                    "SELECT offset, file_id, anchor, seq, status, usage_offset "
                    "FROM checkpoint WHERE singleton = 1"
                ).fetchone
            )
        match row:
            case None:
                return Checkpoint(0, "", "", 0, "", 0)
            case (
                int() as offset,
                str() as file_id,
                str() as anchor,
                int() as seq,
                str() as status,
                int() as usage_offset,
            ):
                return Checkpoint(offset, file_id, anchor, seq, status, usage_offset)
            case _:
                raise ValueError("Malformed Bridge checkpoint")

    def _stage(
        self, conn: Connection, point: Checkpoint, payloads: Sequence[BridgePayload]
    ) -> None:
        seq = point.seq
        for payload in payloads:
            seq += 1
            event = BridgeEvent(
                binding_id=self.binding.binding_id,
                generation=self.binding.generation,
                event_id=f"event-{seq}",
                seq=seq,
                payload=payload,
            )
            _ = conn.execute(
                "INSERT INTO event_outbox VALUES (?, ?)", (seq, event.model_dump_json())
            )
        _ = conn.execute(
            "INSERT INTO checkpoint VALUES (1, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET offset = excluded.offset, "
            "file_id = excluded.file_id, anchor = excluded.anchor, "
            "seq = excluded.seq, status = excluded.status, "
            "usage_offset = excluded.usage_offset",
            (
                point.offset,
                point.file_id,
                point.anchor,
                seq,
                point.status,
                point.usage_offset,
            ),
        )

    def stage(
        self,
        point: Checkpoint,
        payloads: Sequence[BridgePayload],
        openings: Sequence[NativeOpening] = (),
    ) -> None:
        with self._write() as conn:
            self._stage(conn, point, (*payloads, *self._context_events(conn, openings)))

    def _context_events(
        self, conn: Connection, openings: Sequence[NativeOpening]
    ) -> Generator[BridgeArp]:
        for opening in openings:
            row = object_of(
                conn.execute(
                    "UPDATE attempts SET in_context = 1 WHERE native_key = ? AND in_context = 0 "
                    "RETURNING operation_id",
                    (opening.native_key,),
                ).fetchone
            )
            if row is None:
                continue
            match row:
                case (str() as operation,):
                    yield BridgeArp(
                        event=InputInContext(operation, opening.turn_id, self.binding.generation)
                    )
                case _:
                    raise ValueError("Malformed Bridge input opening")
        _ = conn.execute("DELETE FROM attempts WHERE in_context = 1 AND acked = 1")

    def pending(self, limit: int) -> list[BridgeEvent]:
        with self._read() as conn:
            rows = object_sequence(
                conn.execute(
                    "SELECT event_json FROM event_outbox ORDER BY seq LIMIT ?", (limit,)
                ).fetchall()
            )
        result: list[BridgeEvent] = []
        for row in rows:
            match row:
                case (str() as data,):
                    result.append(BridgeEvent.model_validate_json(data))
                case _:
                    raise ValueError("Malformed Bridge outbox event")
        return result

    def release(self, watermark: int) -> None:
        with self._write() as conn:
            _ = conn.execute("DELETE FROM event_outbox WHERE seq <= ?", (watermark,))

    def rebase(self, watermark: int) -> None:
        with self._write() as conn:
            _ = conn.execute("DELETE FROM event_outbox")
            self._stage(conn, Checkpoint(0, "", "", watermark, "", 0), [BridgeProjectionReset()])

    def attempt(self, operation_id: str) -> tuple[str, bool] | None:
        with self._read() as conn:
            row = object_of(
                conn.execute(
                    "SELECT native_key, admitted FROM attempts WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone
            )
        match row:
            case None:
                return None
            case (str() as key, int() as admitted):
                return key, bool(admitted)
            case _:
                raise ValueError("Malformed Bridge input attempt")

    def start_attempt(self, operation_id: str, native_key: str) -> None:
        with self._write() as conn:
            _ = conn.execute(
                "INSERT INTO attempts (operation_id, native_key, admitted) VALUES (?, ?, 0)",
                (operation_id, native_key),
            )

    def admitted(self, operation_id: str) -> None:
        with self._write() as conn:
            _ = conn.execute(
                "UPDATE attempts SET admitted = 1 WHERE operation_id = ?", (operation_id,)
            )

    def acknowledge(self, operation_id: str) -> None:
        with self._write() as conn:
            _ = conn.execute(
                "UPDATE attempts SET acked = 1 WHERE operation_id = ?", (operation_id,)
            )
            _ = conn.execute(
                "DELETE FROM attempts WHERE operation_id = ? AND in_context = 1", (operation_id,)
            )

    def unresolved_native_keys(self) -> tuple[str, ...]:
        """Return durable native keys awaiting either admission or model-context confirmation."""
        with self._read() as conn:
            rows = object_sequence(
                conn.execute(
                    "SELECT native_key FROM attempts WHERE in_context = 0 OR admitted = 0"
                ).fetchall()
            )
        keys: list[str] = []
        for row in rows:
            match row:
                case (str() as key,):
                    keys.append(key)
                case _:
                    raise ValueError("Malformed Bridge input attempt")
        return tuple(keys)


def open_state(path: Path, binding: BridgeBinding, *, darwin: bool) -> BridgeState:
    BRIDGE_DB.ensure(path, darwin=darwin, timeout_s=_TIMEOUT)
    return BridgeState(path, binding, darwin)
