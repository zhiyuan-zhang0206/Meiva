from collections.abc import Callable
from functools import partial
from pathlib import Path
from uuid import UUID

from base.api_contracts.host.host_capability_wire import BornAncestor
from meiva.support.context import HostedContext

from ..interactions.external_mcp_bridge import HostExternalMcpBridge


def standing_context(
    bridge: HostExternalMcpBridge, shared_memory: Path
) -> Callable[[UUID], HostedContext]:
    def ancestors(agent: UUID) -> tuple[tuple[BornAncestor, Path | None], ...]:
        chain = bridge.capabilities.born_chain(agent)
        workspaces = bridge.capabilities.ancestor_workspaces(chain)
        return tuple((row, workspaces.get(row.uuid)) for row in chain)

    def context(agent: UUID) -> HostedContext:
        return HostedContext(
            bridge.local_node,
            shared_memory,
            partial(ancestors, agent),
        )

    return context
