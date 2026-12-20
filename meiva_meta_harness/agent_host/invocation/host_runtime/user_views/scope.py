from collections.abc import Awaitable, Callable
from uuid import UUID

from base.api_contracts.host.agent_roster import RosterAgent
from meiva_meta_harness.agent_host.invocation.host_local import HostScopeCheck
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction
from meiva_meta_harness.cluster.authority.peer_contract.authority import AuthorityState
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

type JSONAnswer = tuple[int, bytes, str]
type ReadAgentRows = Callable[[], Awaitable[tuple[RosterAgent, ...]]]
type ApplyUser = Callable[[UserAction, UUID, bytes, HostScopeCheck], Awaitable[JSONAnswer]]


# meiva:note
# The authorization of a user action applied on `local` (the local node itself for a local
# caller): `local` still hosts the Agent writably in its registry.
def local_host_scope(local: str) -> HostScopeCheck:
    def authorize(state: AuthorityState) -> None:
        if not state.writable or state.host_node != local:
            raise NotCurrentHostError("user placement changed during authorization")

    return authorize
