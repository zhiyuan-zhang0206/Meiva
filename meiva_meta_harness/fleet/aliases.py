"""Immutable alias bindings learned from verified Peer birth receipts."""

import asyncio
from functools import partial
from sqlite3 import Connection
from uuid import UUID

from base.host.boundary.untyped import object_of
from meiva.support.host_sdk import SpawnAgent
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    BirthCallerScope,
    ManagedBirthService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.agent_numbers import (
    AgentNumberStore,
)
from meiva_meta_harness.cluster.authority.peer_contract.trust import (
    AgentNumberConflictError,
    PeerContractError,
)


class RemoteAliases:
    def number(self, conn: Connection, agent: UUID) -> int | None:
        match object_of(
            conn.execute(
                "SELECT alias FROM host_remote_agent_numbers WHERE agent = ?", (str(agent),)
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
            conn.execute(
                "SELECT agent FROM host_remote_agent_numbers WHERE alias = ?", (alias,)
            ).fetchone
        ):
            case (str() as agent,):
                return UUID(agent)
            case None:
                return None
            case _:
                raise PeerContractError("Malformed durable Agent UUID for number")

    def record(self, conn: Connection, local: AgentNumberStore, agent: UUID, alias: int) -> None:
        if not conn.in_transaction:
            raise PeerContractError("Agent numbers require a local write transaction")
        if agent.version != 7 or type(alias) is not int or alias <= 0:
            raise PeerContractError("Remote Agent number requires a UUIDv7 and positive alias")
        existing_alias = local.number(conn, agent) or self.number(conn, agent)
        existing_agent = local.agent(conn, alias) or self.agent(conn, alias)
        if existing_alias == alias and existing_agent == agent:
            return
        if existing_alias is not None or existing_agent is not None:
            raise AgentNumberConflictError("Remote Agent number conflicts with an existing binding")
        _ = conn.execute(
            "INSERT INTO host_remote_agent_numbers (agent, alias) VALUES (?, ?)",
            (str(agent), alias),
        )

    def remember(self, birth: ManagedBirthService, agent: UUID, alias: int) -> None:
        birth.write_number_binding(partial(self.record, agent=agent, alias=alias))

    async def receive_birth(
        self,
        birth: ManagedBirthService,
        parent: UUID,
        parent_alias: int | None,
        request: SpawnAgent,
        scope: BirthCallerScope,
    ) -> tuple[UUID, int]:
        if parent_alias is not None:
            await asyncio.to_thread(self.remember, birth, parent, parent_alias)
        return await birth.create_remote_child(parent, request, scope)
