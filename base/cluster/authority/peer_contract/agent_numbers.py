# meiva:link base/cluster/docs/peer-contract.md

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
class AgentNumberStore:
    node: str
    source: AgentNumbering

    def validate_aliases(self, aliases: LegacyAgentAliases | None) -> None:
        if aliases is not None and max(aliases.by_alias, default=0) > self.source.frozen_maximum:
            raise PeerContractError("Number allocation would overlap the frozen Agent aliases")
        if self.source.frozen_maximum == 0 and self.source.source_sha256 != body_digest(b""):
            raise PeerContractError("A new Agent namespace must explicitly declare an empty source")
        _ = self.source.alias(self.node, 0)

    def initialize(self, conn: Connection) -> None:
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS host_agent_number_head (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                namespace TEXT NOT NULL,
                next_ordinal INTEGER NOT NULL CHECK (next_ordinal >= 0)
            ) STRICT
        """)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS host_agent_numbers (
                agent TEXT UNIQUE NOT NULL,
                alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
            ) STRICT
        """)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS host_remote_agent_numbers (
                agent TEXT PRIMARY KEY,
                alias INTEGER UNIQUE NOT NULL CHECK (alias > 0)
            ) STRICT
        """)
        namespace = body_digest(
            f"{self.node}:{self.source.source_sha256}:{self.source.alias(self.node, 0)}".encode()
        )
        _ = conn.execute(
            "INSERT INTO host_agent_number_head (singleton, namespace, next_ordinal) "
            "VALUES (1, ?, 0) ON CONFLICT DO NOTHING",
            (namespace,),
        )
        row = object_of(
            conn.execute(
                "SELECT namespace FROM host_agent_number_head WHERE singleton = 1"
            ).fetchone
        )
        if row != (namespace,):
            raise PeerContractError(
                "The durable Agent number namespace does not match the configured Agent numbering"
            )

    def next_alias(self, conn: Connection) -> int:
        row = object_of(
            conn.execute(
                "SELECT next_ordinal FROM host_agent_number_head WHERE singleton = 1"
            ).fetchone
        )
        match row:
            case (int() as ordinal,):
                return self.source.alias(self.node, ordinal)
            case _:
                raise PeerContractError("Agent number slot has no durable counter")

    def allocate(self, conn: Connection, agent: UUID) -> int:
        if not conn.in_transaction:
            raise PeerContractError("Agent numbers require a local write transaction")
        if agent.version != 7:
            raise PeerContractError("Agent number allocation requires a UUIDv7 birth")
        head = object_of(
            conn.execute(
                "UPDATE host_agent_number_head SET next_ordinal = next_ordinal + 1 "
                "WHERE singleton = 1 RETURNING next_ordinal - 1"
            ).fetchone
        )
        match head:
            case (int() as ordinal,):
                alias = self.source.alias(self.node, ordinal)
            case _:
                raise PeerContractError("Agent number slot has no durable counter")
        _ = conn.execute(
            "INSERT INTO host_agent_numbers (agent, alias) VALUES (?, ?)",
            (str(agent), alias),
        )
        return alias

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
            "INSERT INTO host_remote_agent_numbers (agent, alias) VALUES (?, ?)",
            (str(agent), alias),
        )

    def number(self, conn: Connection, agent: UUID) -> int | None:
        for query in (
            "SELECT alias FROM host_agent_numbers WHERE agent = ?",
            "SELECT alias FROM host_remote_agent_numbers WHERE agent = ?",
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
            "SELECT agent FROM host_agent_numbers WHERE alias = ?",
            "SELECT agent FROM host_remote_agent_numbers WHERE alias = ?",
        ):
            match object_of(conn.execute(query, (alias,)).fetchone):
                case (str() as agent,):
                    return UUID(agent)
                case None:
                    continue
                case _:
                    raise PeerContractError("Malformed durable Agent UUID for number")
        return None
