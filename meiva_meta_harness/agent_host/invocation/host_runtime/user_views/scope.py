from collections.abc import Awaitable, Callable
from uuid import UUID

from base.api_contracts.host.agent_roster import RosterAgent
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction

type JSONAnswer = tuple[int, bytes, str]
type ReadAgentRows = Callable[[], Awaitable[tuple[RosterAgent, ...]]]
type ApplyUser = Callable[[UserAction, UUID, bytes], Awaitable[JSONAnswer]]
