from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from uuid import UUID

from base.agents.context import HostedContext
from base.agents.incarnation.host_capability_wire import BornAncestor
from meiva_builtins.features.registry import builtin_registry

from ..config import AgentConfig
from ..interactions.external_mcp_bridge import HostExternalMcpBridge


def standing_context(
    entries: Mapping[UUID, AgentConfig], bridge: HostExternalMcpBridge, shared_memory: Path
) -> Callable[[UUID], HostedContext]:
    extensions = builtin_registry().hosted_prompt()

    def ancestors(agent: UUID) -> tuple[tuple[BornAncestor, Path | None], ...]:
        return tuple((row, workspace(row)) for row in bridge.capabilities.born_chain(agent))

    def workspace(row: BornAncestor) -> Path | None:
        if row.machine == bridge.local_node:
            target = bridge.resolve_alias(row.agent_id)
            entry = entries.get(target) if target is not None else None
            if entry is not None:
                return entry.workspace
        return None

    def context(agent: UUID) -> HostedContext:
        return HostedContext(
            entries[agent].workspace,
            bridge.local_node,
            shared_memory,
            partial(ancestors, agent),
            extensions,
        )

    return context
