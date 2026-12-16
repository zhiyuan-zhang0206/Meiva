from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.host_write import AgentFrozenError, NotCurrentHostError
from base.agents.runtime_events.host_provider_writer import (
    acquire_provider_writer,
    holds_provider_writer,
    provider_writer_pending,
    release_provider_writer,
)
from base.agents.to_user.delivery.sqlite_store import append_publication_reference
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of, object_sequence
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_store import record_directory_activity
from services.agent_runner.agent_host.invocation.provider.agy_background_record import (
    AgyBackgroundRecord,
    read_agy_background_reply,
)

from .reply import public_reply

_CREATE = """
CREATE TABLE IF NOT EXISTS host_agy_background (
    publication_id INTEGER PRIMARY KEY CHECK (publication_id > 0),
    source_key BLOB NOT NULL UNIQUE CHECK (length(source_key) = 32),
    generation INTEGER NOT NULL CHECK (generation >= 0),
    evidence TEXT NOT NULL
) STRICT
"""
_CREATE_UNCERTAIN = """
CREATE TABLE IF NOT EXISTS host_agy_background_uncertain (
    writer TEXT PRIMARY KEY,
    generation INTEGER NOT NULL CHECK (generation >= 0),
    unconfirmed INTEGER NOT NULL CHECK (unconfirmed > 0)
) STRICT
"""


@dataclass(frozen=True, slots=True)
class HostAgyBackground:
    writes: HostLocalWrites
    now: Callable[[], datetime]
    homes: dict[UUID, Path]

    def reserve(self, agent: UUID, generation: int, writer: UUID) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.placement.generation != generation:
                raise NotCurrentHostError("Provider writer has a stale generation")
            if not authority.writable:
                raise AgentFrozenError("Agent is frozen for transfer")
            acquire_provider_writer(conn, writer=writer, generation=generation)

    def writable(self, agent: UUID, generation: int, writer: UUID) -> bool:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, authority):
            return (
                authority.writable
                and authority.placement.generation == generation
                and holds_provider_writer(conn, writer=writer, generation=generation)
            )

    def retired(self, agent: UUID, generation: int, writer: UUID, *, unconfirmed: int = 0) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _authority):
            if unconfirmed:
                _ = migrate_agent_db(conn)
                _ = conn.execute(_CREATE_UNCERTAIN)
                _ = conn.execute(
                    "INSERT INTO host_agy_background_uncertain "
                    "(writer, generation, unconfirmed) VALUES (?, ?, ?)",
                    (str(writer), generation, unconfirmed),
                )
            release_provider_writer(conn, writer=writer, generation=generation)

    def retire_stale_writer(self, agent: UUID) -> bool:
        """Retire a dead-process provider writer lock on startup recovery if writable."""
        with self.writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if not authority.writable or not provider_writer_pending(conn):
                return False
            row = object_of(
                conn.execute(
                    "SELECT writer, generation FROM host_provider_writer WHERE singleton = 1"
                ).fetchone
            )
            match row:
                case (str() as raw_writer, int() as writer_generation):
                    writer = UUID(raw_writer)
                case _:
                    raise ValueError("Invalid Antigravity provider writer row")
            if writer_generation > authority.placement.generation:
                return False
            release_provider_writer(conn, writer=writer, generation=writer_generation)
        logger.warning(
            "Retired stale Antigravity provider writer {} for agent {} on startup recovery",
            writer,
            agent,
        )
        return True

    def publish(
        self,
        agent: UUID,
        generation: int,
        writer: UUID,
        evidence: AgyBackgroundRecord,
        *,
        prefixed: bool = False,
    ) -> None:
        if prefixed:
            evidence = evidence.model_copy(update={"reply_mode": "prefix"})
        if _public_reply(self.homes[agent], evidence) is None:
            return
        business_key = f"meiva.owner-agy.background.v1:{evidence.session_id}:{evidence.start}"
        source = sha256(business_key.encode()).digest()
        with self.writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.placement.generation != generation or not holds_provider_writer(
                conn, writer=writer, generation=generation
            ):
                raise NotCurrentHostError("Background reply has no current provider writer")
            _ = migrate_agent_db(conn)
            _ = conn.execute(_CREATE)
            original = _read_evidence(conn, source)
            if original is not None:
                if original != evidence:
                    raise ValueError(
                        "Antigravity background reply differs from its committed evidence"
                    )
                return
            now = self.now()
            publication = append_publication_reference(
                conn, business_key, source, mode=evidence.reply_mode or "naive", created_at=now
            )
            record_directory_activity(conn, now)
            _ = conn.execute(
                "INSERT INTO host_agy_background "
                "(publication_id, source_key, generation, evidence) VALUES (?, ?, ?, ?)",
                (publication.id, source, generation, evidence.model_dump_json()),
            )

    def read_page(
        self, agent: UUID, *, after_id: int, limit: int
    ) -> tuple[int, tuple[tuple[int, AgyBackgroundRecord, str], ...]]:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _authority):
            uncertain = _unconfirmed(conn)
            if not _has_schema(conn, "host_agy_background"):
                return uncertain, ()
            rows = object_sequence(
                conn.execute(
                    "SELECT publication_id, evidence FROM host_agy_background "
                    "WHERE publication_id > ? ORDER BY publication_id LIMIT ?",
                    (after_id, limit),
                ).fetchall()
            )
        return uncertain, tuple(_verified_reply(self.homes[agent], row) for row in rows)


def _has_schema(conn: Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = ? AND type = 'table'", (name,)
        ).fetchone()
        is not None
    )


def _unconfirmed(conn: Connection) -> int:
    if _has_schema(conn, "host_agy_background_uncertain"):
        row = conn.execute(
            "SELECT COALESCE(SUM(unconfirmed), 0) FROM host_agy_background_uncertain"
        )
        match object_of(row.fetchone):
            case (int() as value,):
                return value
            case _:
                raise ValueError("Invalid Antigravity unconfirmed background count")
    return 0


def _read_evidence(conn: Connection, source: bytes) -> AgyBackgroundRecord | None:
    result = conn.execute(
        "SELECT evidence FROM host_agy_background WHERE source_key = ?", (source,)
    )
    match object_of(result.fetchone):
        case None:
            return None
        case (str() as evidence,):
            return AgyBackgroundRecord.model_validate_json(evidence)
        case _:
            raise ValueError("Invalid Antigravity background evidence")


def _verified_reply(home: Path, row: object) -> tuple[int, AgyBackgroundRecord, str]:
    match row:
        case (int() as index, str() as evidence):
            record = AgyBackgroundRecord.model_validate_json(evidence)
            body = _public_reply(home, record)
            if body is None:
                raise ValueError("Antigravity background record has no public reply")
            return index, record, body
        case _:
            raise ValueError("Invalid Antigravity background evidence")


def _public_reply(home: Path, record: AgyBackgroundRecord) -> str | None:
    raw = read_agy_background_reply(home, record)
    return public_reply(raw, record.reply_mode or "naive")
