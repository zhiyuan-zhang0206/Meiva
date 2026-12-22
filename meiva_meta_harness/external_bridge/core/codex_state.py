"""Atomically stage Codex projections, native input evidence and delivery events."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Connection
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBinding,
    BridgePayload,
    BridgeProjection,
)
from base.api_contracts.harness.arp.events import AckSignal, InputInContext, InputReceived
from base.db.sqlite.schema import SqliteSchema
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.storage.schemas.bridge import CODEX_BRIDGE_DB

from .state import BridgeState, Checkpoint

type Origin = Literal["bridge", "native", "unknown"]


class TurnView(BaseModel):
    model_config = ConfigDict(strict=True)
    origin: Origin | None = None
    completed: bool = False
    items: dict[str, BridgeProjection] = Field(default_factory=dict)
    usage_steps: int = 0
    last_usage_total: tuple[int, int, int, int, int] | None = None


@dataclass(frozen=True, slots=True)
class NativeInput:
    operation: str
    key: str
    expected: str | None
    admitted: str | None
    context_item: str | None
    # `expected` refused the last attempt and Codex took nothing, so the input may be sent again.
    rejected: bool


_INPUT_ROW = TypeAdapter(tuple[str, str, str | None, str | None, str | None, Literal[0, 1]])


def _input(row: object) -> NativeInput | None:
    if row is None:
        return None
    op, key, expected, admitted, item, rejected = _INPUT_ROW.validate_python(row, strict=True)
    return NativeInput(op, key, expected, admitted, item, rejected=bool(rejected))


_BY_KEY = (
    "SELECT operation_id, native_key, expected_turn, admitted_turn, context_item, rejected "
    "FROM codex_inputs WHERE native_key = ?"
)
_BY_OPERATION = (
    "SELECT operation_id, native_key, expected_turn, admitted_turn, context_item, rejected "
    "FROM codex_inputs WHERE operation_id = ?"
)


@dataclass(slots=True)
class CodexEdit:
    conn: Connection
    point: Checkpoint
    generation: int
    payloads: list[BridgePayload] = field(default_factory=list)

    def turn(self, turn_id: str) -> TurnView:
        row = object_of(
            self.conn.execute(
                "SELECT projection FROM codex_turns WHERE turn_id = ?", (turn_id,)
            ).fetchone
        )
        match row:
            case (str() as data,):
                return TurnView.model_validate_json(data)
            case None:
                return TurnView()
            case _:
                raise ValueError("Malformed Codex Bridge turn state")

    def put_turn(self, turn_id: str, view: TurnView) -> None:
        _ = self.conn.execute(
            "INSERT INTO codex_turns VALUES (?, ?) "
            "ON CONFLICT(turn_id) DO UPDATE SET projection = excluded.projection",
            (turn_id, view.model_dump_json()),
        )

    def for_key(self, key: str) -> NativeInput | None:
        return _input(object_of(self.conn.execute(_BY_KEY, (key,)).fetchone))

    def receive(self, native: NativeInput, turn_id: str) -> None:
        if native.admitted is not None:
            if native.admitted != turn_id:
                raise ValueError("Codex input admission changed provider turn")
            return
        _ = self.conn.execute(
            "UPDATE codex_inputs SET admitted_turn = ? WHERE native_key = ?",
            (turn_id, native.key),
        )
        self.payloads.append(
            BridgeArp(event=InputReceived(native.operation, AckSignal.STRONG, self.generation))
        )

    def in_context(self, native: NativeInput, turn_id: str, item_id: str) -> None:
        if native.context_item is not None:
            if native.context_item != item_id:
                raise ValueError("Codex input key appeared on multiple items")
            return
        self.receive(native, turn_id)
        _ = self.conn.execute(
            "UPDATE codex_inputs SET context_item = ? WHERE native_key = ?", (item_id, native.key)
        )
        self.payloads.append(
            BridgeArp(event=InputInContext(native.operation, turn_id, self.generation))
        )


class CodexState(BridgeState):
    __slots__ = ()
    schema: ClassVar[SqliteSchema] = CODEX_BRIDGE_DB

    @contextmanager
    def edit(self) -> Generator[CodexEdit]:
        point = self.checkpoint()
        with self._write() as conn:
            edit = CodexEdit(conn, point, self.binding.generation)
            yield edit
            if edit.payloads or edit.point != point:
                self._stage(conn, edit.point, edit.payloads)

    def native_input(self, operation: str) -> NativeInput | None:
        with self._read() as conn:
            return _input(object_of(conn.execute(_BY_OPERATION, (operation,)).fetchone))

    def live_usage_turns(self) -> frozenset[str]:
        with self._read() as conn:
            rows = object_sequence(
                conn.execute("SELECT turn_id, projection FROM codex_turns").fetchall()
            )
        found: set[str] = set()
        for row in rows:
            match row:
                case (str() as turn_id, str() as data):
                    if TurnView.model_validate_json(data).usage_steps > 0:
                        found.add(turn_id)
                case _:
                    raise ValueError("Malformed Codex Bridge turn state")
        return frozenset(found)

    def record(self, operation: str, key: str, expected: str | None) -> NativeInput:
        """Store an attempt before it is sent; a new one replaces a refused one."""
        with self._write() as conn:
            _ = conn.execute(
                "INSERT INTO codex_inputs (operation_id, native_key, expected_turn) VALUES (?, ?, ?) "
                "ON CONFLICT(operation_id) DO UPDATE "
                "SET expected_turn = excluded.expected_turn, rejected = 0",
                (operation, key, expected),
            )
        return NativeInput(operation, key, expected, None, None, rejected=False)

    def reject(self, operation: str) -> None:
        with self._write() as conn:
            _ = conn.execute(
                "UPDATE codex_inputs SET rejected = 1 WHERE operation_id = ?", (operation,)
            )


def open_codex_state(path: Path, binding: BridgeBinding, *, darwin: bool) -> CodexState:
    CODEX_BRIDGE_DB.ensure(path, darwin=darwin, timeout_s=2)
    return CodexState(path, binding, darwin)
