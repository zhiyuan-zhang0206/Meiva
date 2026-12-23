from typing import Protocol
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_local import HostScopeCheck
from meiva_meta_harness.domain.inbox.host_write import InboundRequest

# Who calls: an Agent hosted here, or `NODE_CALLER`, this node for a caller that is no Agent
# (an external MCP client). A node call reaches the target as `external:mcp`.
type CallSource = UUID | None
NODE_CALLER: CallSource = None


class TurnCancelPort(Protocol):
    def running_inbox(self, agent: UUID) -> int | None: ...

    def running_turn_id(self, agent: UUID) -> str | None: ...

    async def interrupt_with_reason(
        self, request: InboundRequest, *, selected: str | None, authorize: HostScopeCheck
    ) -> tuple[bool, int | None]: ...

    async def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool: ...
