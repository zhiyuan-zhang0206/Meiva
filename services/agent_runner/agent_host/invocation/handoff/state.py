from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.agents.incarnation.identity import parse_agent_uuid
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.atomic_io import fsync_parent
from base.host.private_storage import ensure_private_file
from base.paths.private_dir import ensure_private_dir

from ..owner_local import OwnerLocalNode
from .evidence import HandoffError


@dataclass(frozen=True, slots=True)
class HandoffDatabase:
    path: Path
    darwin: bool
    timeout_s: float

    def read(self) -> AbstractContextManager[Connection]:
        return read_transaction(self.path, timeout_s=self.timeout_s)

    def write(self) -> AbstractContextManager[Connection]:
        return write_transaction(self.path, darwin=self.darwin, timeout_s=self.timeout_s)

    def prepare_parent(self) -> None:
        _ = ensure_private_dir(self.path.parent)
        ensure_private_file(self.path)
        fsync_parent(self.path.parent)

    def outgoing_snapshot(self, generation: int) -> Path:
        snapshot = self.path.parent / f"handoff-{generation}.db"
        if snapshot.resolve() != snapshot:
            raise HandoffError("source snapshot path escapes the agent state directory")
        return snapshot


@dataclass(frozen=True, slots=True)
class HandoffNode:
    node: OwnerLocalNode

    @property
    def local_node(self) -> str:
        return self.node.local_node

    @property
    def darwin(self) -> bool:
        return self.node.darwin

    @property
    def timeout_s(self) -> float:
        return self.node.timeout_s

    @property
    def agent_state_dir(self) -> Path:
        return self.node.agent_state_dir

    @contextmanager
    def locked_agent(
        self, agent: UUID, *, receiving: bool = False
    ) -> Generator[tuple[ClusterTrust, HandoffDatabase, AgentAuthorityStore]]:
        path = self.node.agent_state_dir / str(parse_agent_uuid(agent)) / "agent.db"
        with self.node.commit_gate:
            if path.resolve() != path:
                raise HandoffError("agent database must belong to the locked daemon home")
            with read_transaction(self.node.node_database, timeout_s=self.timeout_s) as conn:
                trust = self.node.membership.read(conn)
            if trust is None:
                raise HandoffError("signed node membership has not been installed")
            _ = trust.require_active(self.local_node)
            if not receiving and not path.is_file():
                raise HandoffError("agent has no database on this node")
            yield (
                trust,
                HandoffDatabase(path, self.darwin, self.timeout_s),
                AgentAuthorityStore(trust.cluster_id, agent, self.local_node),
            )
