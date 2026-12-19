# meiva:link base/cluster/docs/peer-contract.md

from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.host.boundary.untyped import object_of

__all__ = ["AgentAuthorityStore"]


@dataclass(frozen=True, slots=True)
class AgentAuthorityStore:
    cluster_id: str
    agent: UUID
    local_node: str

    def create_schema(self, connection: Connection) -> None:
        self._require_transaction(connection)
        _ = connection.execute("""
            CREATE TABLE IF NOT EXISTS host_authority (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                cluster_id TEXT NOT NULL,
                agent TEXT NOT NULL
            ) STRICT
        """)
        _ = connection.execute(
            "INSERT OR IGNORE INTO host_authority (singleton, cluster_id, agent) VALUES (1, ?, ?)",
            (self.cluster_id, str(self.agent)),
        )
        _ = self.read(connection)

    def read(self, connection: Connection) -> AuthorityState:
        self._require_transaction(connection)
        row = connection.execute("SELECT cluster_id, agent FROM host_authority WHERE singleton = 1")
        match object_of(row.fetchone):
            case (str() as cluster_id, str() as agent):
                if (cluster_id, agent) != (self.cluster_id, str(self.agent)):
                    raise PeerContractError("agent authority database belongs to another scope")
            case _:
                raise PeerContractError("agent authority scope is missing or malformed")
        return AuthorityState(self.agent, local_node=self.local_node)

    def _require_transaction(self, connection: Connection) -> None:
        if not connection.in_transaction:
            raise PeerContractError("agent authority requires an open write transaction")
