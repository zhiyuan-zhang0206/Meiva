# meiva:link meiva_meta_harness/domain/peer_contract/docs/peer-contract.md

from dataclasses import dataclass
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.host.boundary.untyped import object_of
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.domain.peer_contract.trust import (
    AgentNumbering,
    PeerContractError,
    body_digest,
)


class HistoricalAgentNumbers(Protocol):
    def number(self, conn: Connection, agent: UUID) -> int | None: ...

    def agent(self, conn: Connection, alias: int) -> UUID | None: ...


def has_durable_number_head(conn: Connection) -> bool:
    """Return whether ``host.db`` already holds a durable Agent number head row."""
    return (
        conn.execute("SELECT 1 FROM host_agent_number_head WHERE singleton = 1").fetchone()
        is not None
    )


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

    def number(self, conn: Connection, agent: UUID) -> int | None:
        match object_of(
            conn.execute(
                "SELECT alias FROM host_agent_numbers WHERE agent = ?", (str(agent),)
            ).fetchone
        ):
            case (int() as alias,):
                return alias
            case None:
                return None
            case _:
                raise PeerContractError("Malformed durable Agent number")

    def agent(self, conn: Connection, alias: int) -> UUID | None:
        match object_of(
            conn.execute("SELECT agent FROM host_agent_numbers WHERE alias = ?", (alias,)).fetchone
        ):
            case (str() as agent,):
                return UUID(agent)
            case None:
                return None
            case _:
                raise PeerContractError("Malformed durable Agent UUID for number")
