# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from typing import Literal

from base.agents.inbox.host_write import NotCurrentHostError
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of
from base.native_process.runtime_incarnation import (
    ClaimAttempt,
    InterruptReason,
    RuntimeIncarnation,
    StopReceipt,
    StopRequest,
)

type OwnerNativeStopKind = Literal["interrupt", "stall"]


def has_native_admission(conn: Connection, inbox_id: int) -> bool:
    has_schema = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_native_admissions'"
        ).fetchone
    ) == (1,)
    return has_schema and object_of(
        conn.execute(
            "SELECT 1 FROM host_native_admissions WHERE inbox_id = ?", (inbox_id,)
        ).fetchone
    ) == (1,)


@dataclass(frozen=True, slots=True)
class NativeStopJournal:
    incarnation: RuntimeIncarnation
    attempt: ClaimAttempt
    turn: int

    def _identity(self) -> tuple[int, int, str, str, str, int, str]:
        lease = self.incarnation.write_lease
        if lease is None:
            raise ValueError("Native admission requires a write lease")
        return (
            self.attempt.row_id,
            self.incarnation.agent_id,
            self.incarnation.generation.hex,
            self.incarnation.owner.hex,
            lease.id.hex,
            self.turn,
            self.attempt.claimed_at.isoformat(),
        )

    def admit(self, conn: Connection) -> None:
        _ = migrate_agent_db(conn)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS host_native_admissions (
                inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
                agent_id INTEGER NOT NULL CHECK (agent_id > 0),
                runtime_generation TEXT NOT NULL CHECK (length(runtime_generation) = 32),
                runtime_host TEXT NOT NULL CHECK (length(runtime_host) = 32),
                lease_id TEXT NOT NULL UNIQUE CHECK (length(lease_id) = 32),
                turn INTEGER NOT NULL CHECK (turn > 0),
                claimed_at TEXT NOT NULL
            ) STRICT
            """)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS host_native_stops (
                command_id INTEGER PRIMARY KEY,
                inbox_id INTEGER NOT NULL REFERENCES host_native_admissions(inbox_id),
                kind TEXT NOT NULL CHECK (kind IN ('interrupt', 'stall')),
                deadline TEXT NOT NULL,
                outcome TEXT CHECK (outcome IN ('stopped', 'target_gone')),
                checkpoint_id TEXT,
                UNIQUE (inbox_id, kind),
                CHECK (checkpoint_id IS NULL OR outcome IS NOT NULL)
            ) STRICT
            """)
        row = conn.execute(
            "INSERT INTO host_native_admissions "
            "(inbox_id, agent_id, runtime_generation, runtime_host, lease_id, turn, claimed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (inbox_id) DO NOTHING",
            self._identity(),
        )
        if row.rowcount != 1:
            raise NotCurrentHostError("owner inbox already has a Native admission")

    def require(self, conn: Connection) -> None:
        identity = object_of(
            conn.execute(
                "SELECT inbox_id, agent_id, runtime_generation, runtime_host, lease_id, turn, "
                "claimed_at FROM host_native_admissions WHERE inbox_id = ?",
                (self.attempt.row_id,),
            ).fetchone
        )
        if identity != self._identity():
            raise NotCurrentHostError("Native admission differs from the original owner claim")

    def claim(
        self, conn: Connection, kind: OwnerNativeStopKind, *, deadline: datetime
    ) -> StopRequest:
        _ = conn.execute(
            "INSERT INTO host_native_stops (inbox_id, kind, deadline) VALUES (?, ?, ?) "
            "ON CONFLICT (inbox_id, kind) DO NOTHING",
            (self.attempt.row_id, kind, deadline.isoformat()),
        )
        request = self.read(conn, kind)
        if request is None:
            raise ValueError("Native stop claim is missing")
        return request

    def read(self, conn: Connection, kind: OwnerNativeStopKind) -> StopRequest | None:
        row = object_of(
            conn.execute(
                "SELECT command_id, deadline FROM host_native_stops WHERE inbox_id = ? AND kind = ?",
                (self.attempt.row_id, kind),
            ).fetchone
        )
        if row is None:
            return None
        lease = self.incarnation.write_lease
        match row:
            case (int() as command_id, str() as deadline) if lease is not None:
                user = kind == "interrupt"
                return StopRequest(
                    command_id=command_id,
                    kind=kind,
                    reason=InterruptReason.USER if user else InterruptReason.SYSTEM,
                    source="user" if user else "system:stall_guard",
                    lease_id=lease.id,
                    generation=self.incarnation.generation,
                    turn=self.turn,
                    scope="foreground",
                    deadline=datetime.fromisoformat(deadline),
                    admission_at=self.attempt.claimed_at,
                )
            case _:
                raise ValueError("malformed Native stop claim")

    def outcome(self, conn: Connection, request: StopRequest) -> str | None:
        self._verify_request(conn, request)
        row = object_of(
            conn.execute(
                "SELECT outcome FROM host_native_stops WHERE command_id = ?",
                (request.command_id,),
            ).fetchone
        )
        match row:
            case (str() as outcome,):
                return outcome
            case (None,):
                return None
            case _:
                raise ValueError("malformed Native stop outcome")

    def record(self, conn: Connection, receipt: StopReceipt, *, checkpoint_id: str | None) -> None:
        if receipt.state == "fenced":
            raise ValueError("fenced Native stop cannot settle a local checkpoint")
        previous = self.outcome(conn, receipt.request)
        if previous is not None:
            if previous != receipt.state:
                raise ValueError("Native stop already has a different outcome")
            return
        _ = conn.execute(
            "UPDATE host_native_stops SET outcome = ?, checkpoint_id = ? WHERE command_id = ?",
            (receipt.state, checkpoint_id, receipt.request.command_id),
        )

    def _verify_request(self, conn: Connection, request: StopRequest) -> None:
        match request.kind:
            case "interrupt" | "stall" as kind if self.read(conn, kind) == request:
                return
            case _:
                raise ValueError("Native stop receipt does not match its durable command")
