# meiva:link meiva_meta_harness/domain/peer_contract/docs/peer-contract.md

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Self
from uuid import UUID

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from meiva_meta_harness.domain.peer_contract.trust import (
    AgentNumberConflictError,
    AgentNumbering,
    PeerContractError,
    body_digest,
)
from meiva_meta_harness.storage.schemas.host import HOST_DB

_NUMBER_ROWS = TypeAdapter(list[tuple[str, int]])


# meiva:note
# `host_agent_numbers` is the one record of Agent numbers: the Agents born here and every number
# a peer told this Host. A number never changes, so the maps only grow and answer a lookup
# without opening the database. A birth commits its row with the registry entry and then calls
# `add`; `learn` writes a peer's number itself.
class AgentNumbers:
    def __init__(
        self,
        database: Path,
        rows: Iterable[tuple[UUID, int]] = (),
        *,
        darwin: bool,
        timeout_s: float,
    ) -> None:
        self._database, self._darwin, self._timeout_s = database, darwin, timeout_s
        self._by_agent: dict[UUID, int] = {}
        self._by_number: dict[int, UUID] = {}
        for agent, number in rows:
            self.add(agent, number)

    @classmethod
    def load(cls, database: Path, *, darwin: bool, timeout_s: float) -> Self:
        with HOST_DB.read(database, timeout_s=timeout_s) as conn:
            rows = _NUMBER_ROWS.validate_python(
                object_of(conn.execute("SELECT agent, alias FROM host_agent_numbers").fetchall),
                strict=True,
            )
        return cls(
            database,
            ((UUID(agent), number) for agent, number in rows),
            darwin=darwin,
            timeout_s=timeout_s,
        )

    def number(self, agent: UUID) -> int | None:
        return self._by_agent.get(agent)

    def agent(self, number: int) -> UUID | None:
        return self._by_number.get(number)

    def add(self, agent: UUID, number: int) -> None:
        self._by_agent[agent] = number
        self._by_number[number] = agent

    def learn(self, agent: UUID, number: int) -> None:
        """Record the number a peer assigned; a different binding of either side is a conflict."""
        if agent.version != 7 or type(number) is not int or number <= 0:
            raise PeerContractError("An Agent number binds a UUIDv7 to a positive number")
        with HOST_DB.write(self._database, darwin=self._darwin, timeout_s=self._timeout_s) as conn:
            bound = _NUMBER_ROWS.validate_python(
                object_of(
                    conn.execute(
                        "SELECT agent, alias FROM host_agent_numbers WHERE agent = ? OR alias = ?",
                        (str(agent), number),
                    ).fetchall
                ),
                strict=True,
            )
            if not bound:
                _ = conn.execute(
                    "INSERT INTO host_agent_numbers (agent, alias) VALUES (?, ?)",
                    (str(agent), number),
                )
            elif bound != [(str(agent), number)]:
                raise AgentNumberConflictError("Agent number conflicts with an existing binding")
        self.add(agent, number)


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

    def initialize(self, conn: Connection) -> None:
        if self.source.frozen_maximum == 0 and self.source.source_sha256 != body_digest(b""):
            raise PeerContractError("A new Agent namespace must explicitly declare an empty source")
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
