# meiva:link base/cluster/docs/peer-contract.md

from collections.abc import Callable
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.trust import (
    AgentNumbering,
    PeerContractError,
    body_digest,
)
from base.host.boundary.untyped import object_of


class AgentNumberConflictError(PeerContractError): ...


@dataclass(frozen=True, slots=True)
class AgentNumberReservation:
    agent: UUID
    alias: int


@dataclass(frozen=True, slots=True)
class AgentNumberStore:
    node: str
    source: AgentNumbering

    def validate_cut(self, aliases: LegacyAgentAliases | None, cut: str | None) -> None:
        if (aliases is None) != (cut is None):
            raise PeerContractError("Frozen aliases and their source cut must appear together")
        if aliases is not None and (
            cut != self.source.source_sha256
            or max(aliases.by_alias, default=0) > self.source.frozen_maximum
        ):
            raise PeerContractError("Number allocation would overlap the frozen Agent aliases")
        if self.source.frozen_maximum == 0 and self.source.source_sha256 != body_digest(b""):
            raise PeerContractError("A new Agent namespace must explicitly declare an empty source")
        _ = self.source.alias(self.node, 0)

    def initialize(self, conn: Connection) -> None:
        # domain-owner-ok: SQLite table names (owner_agent_number_head, owner_agent_numbers, owner_remote_agent_numbers) are preserved until Wave 2B migration
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS owner_agent_number_head (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                namespace TEXT NOT NULL,
                next_ordinal INTEGER NOT NULL CHECK (next_ordinal >= 0)
            ) STRICT
        """)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS owner_agent_numbers (
                operation_digest TEXT PRIMARY KEY,
                intent_digest TEXT NOT NULL,
                agent TEXT UNIQUE NOT NULL,
                alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
            ) STRICT
        """)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS owner_remote_agent_numbers (
                agent TEXT PRIMARY KEY,
                alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
            ) STRICT
        """)
        namespace = body_digest(
            f"{self.node}:{self.source.source_sha256}:{self.source.alias(self.node, 0)}".encode()
        )
        _ = conn.execute(
            "INSERT INTO owner_agent_number_head (singleton, namespace, next_ordinal) "
            "VALUES (1, ?, 0) ON CONFLICT DO NOTHING",
            (namespace,),
        )
        row = object_of(
            conn.execute(
                "SELECT namespace FROM owner_agent_number_head WHERE singleton = 1"
            ).fetchone
        )
        if row != (namespace,):
            raise PeerContractError("The durable Agent number slot does not match membership")

    def reserve(
        self,
        conn: Connection,
        operation_digest: str,
        intent_digest: str,
        allocate: Callable[[], UUID],
    ) -> AgentNumberReservation:
        if not conn.in_transaction:
            raise PeerContractError("Agent numbers require a local write transaction")
        row = object_of(
            conn.execute(
                "SELECT intent_digest, agent, alias FROM owner_agent_numbers WHERE operation_digest = ?",
                (operation_digest,),
            ).fetchone
        )
        match row:
            case (str() as intent, str() as agent, int() as alias) if intent == intent_digest:
                return AgentNumberReservation(UUID(agent), alias)
            case None:
                pass
            case _:
                raise AgentNumberConflictError("The operation key identifies another Agent birth")

        head = object_of(
            conn.execute(
                "UPDATE owner_agent_number_head SET next_ordinal = next_ordinal + 1 "
                "WHERE singleton = 1 RETURNING next_ordinal - 1"
            ).fetchone
        )
        match head:
            case (int() as ordinal,):
                alias = self.source.alias(self.node, ordinal)
            case _:
                raise PeerContractError("Agent number slot has no durable counter")
        agent = allocate()
        if agent.version != 7:
            raise PeerContractError("Agent number allocation requires a UUIDv7 birth")
        _ = conn.execute(
            "INSERT INTO owner_agent_numbers (operation_digest, intent_digest, agent, alias) "
            "VALUES (?, ?, ?, ?)",
            (operation_digest, intent_digest, str(agent), alias),
        )
        return AgentNumberReservation(agent, alias)

    def record_remote(self, conn: Connection, agent: UUID, alias: int) -> None:
        if not conn.in_transaction:
            raise PeerContractError("Agent numbers require a local write transaction")
        if agent.version != 7 or type(alias) is not int or alias <= 0:
            raise PeerContractError("Remote Agent number requires a UUIDv7 and positive alias")
        existing_alias = self.number(conn, agent)
        existing_agent = self.agent(conn, alias)
        if existing_alias == alias and existing_agent == agent:
            return
        if existing_alias is not None or existing_agent is not None:
            raise AgentNumberConflictError("Remote Agent number conflicts with an existing binding")
        _ = conn.execute(
            "INSERT INTO owner_remote_agent_numbers (agent, alias) VALUES (?, ?)",
            (str(agent), alias),
        )

    def remote_agents(self, conn: Connection) -> tuple[UUID, ...]:
        cursor = conn.execute("SELECT agent FROM owner_remote_agent_numbers")
        result: list[UUID] = []
        while (row := object_of(cursor.fetchone)) is not None:
            match row:
                case (str() as agent,):
                    result.append(UUID(agent))
                case _:
                    raise PeerContractError("Malformed durable remote Agent UUID")
        return tuple(result)

    def number(self, conn: Connection, agent: UUID) -> int | None:
        for query in (
            "SELECT alias FROM owner_agent_numbers WHERE agent = ?",
            "SELECT alias FROM owner_remote_agent_numbers WHERE agent = ?",
        ):
            match object_of(conn.execute(query, (str(agent),)).fetchone):
                case (int() as alias,):
                    return alias
                case None:
                    continue
                case _:
                    raise PeerContractError("Malformed durable Agent number")
        return None

    def agent(self, conn: Connection, alias: int) -> UUID | None:
        for query in (
            "SELECT agent FROM owner_agent_numbers WHERE alias = ?",
            "SELECT agent FROM owner_remote_agent_numbers WHERE alias = ?",
        ):
            match object_of(conn.execute(query, (alias,)).fetchone):
                case (str() as agent,):
                    return UUID(agent)
                case None:
                    continue
                case _:
                    raise PeerContractError("Malformed durable Agent UUID for number")
        return None
