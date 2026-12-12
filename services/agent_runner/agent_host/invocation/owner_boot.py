from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import Lock
from uuid import UUID

from base.agents.inbox.owner_write import OriginPrincipal, OwnerWake
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.daemon.health import RouteHandler
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.lifecycle.instance import HeldInstanceLock


@dataclass(frozen=True, slots=True)
class OwnerLocalBoot:
    membership: MembershipLog
    timeout_s: float
    admit_inbound: Callable[[OriginPrincipal, UUID], bool]
    waker: OwnerWake
    bind_routes: Callable[[OwnerLocalWrites], Mapping[tuple[str, str], RouteHandler]]
    admit_attention: Callable[[OriginPrincipal, UUID], bool] | None = None

    def open_writer(
        self, instance: HeldInstanceLock, *, local_node: str, darwin: bool
    ) -> OwnerLocalWrites:
        state = instance.claim_owner_home() / "state"
        agents = state / "agents"
        node_database = state / "node.db"
        if any(path.resolve() != path for path in (state, agents, node_database)):
            raise ValueError("owner-local databases must belong to the locked daemon home")
        agents.mkdir(parents=True, exist_ok=True)
        node = OwnerLocalNode(
            agents,
            node_database,
            self.membership,
            local_node,
            darwin=darwin,
            timeout_s=self.timeout_s,
            commit_gate=Lock(),
        )
        return OwnerLocalWrites(
            node, self.admit_inbound, self.waker, admit_attention=self.admit_attention
        )

    def mount(
        self, instance: HeldInstanceLock, *, local_node: str, darwin: bool
    ) -> dict[tuple[str, str], RouteHandler]:
        writes = self.open_writer(instance, local_node=local_node, darwin=darwin)
        routes = dict(self.bind_routes(writes))
        if any(not path.startswith("/owner-local/") for _, path in routes):
            raise ValueError("owner-local routes must use the /owner-local/ namespace")
        return routes
