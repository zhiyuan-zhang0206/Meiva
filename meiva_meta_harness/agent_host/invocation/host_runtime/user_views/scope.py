from collections.abc import Awaitable, Callable
from uuid import UUID

from base.api_contracts.host.agent_roster import RosterAgent
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction

type JSONAnswer = tuple[int, bytes, str]
# The rows of the Agents a Host started, or of the one Agent named by UUID or number, started or not.
type ReadAgentRows = Callable[[UUID | int | None], Awaitable[tuple[RosterAgent, ...]]]
type ApplyUser = Callable[[UserAction, UUID, bytes], Awaitable[JSONAnswer]]
