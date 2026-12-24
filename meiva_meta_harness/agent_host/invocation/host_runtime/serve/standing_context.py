from collections.abc import Callable
from functools import partial
from pathlib import Path
from uuid import UUID

from base.api_contracts.host.host_capability_wire import AncestorRow, MemoryHit
from base.api_contracts.memory_search import MemoryContextBlock
from meiva_meta_harness.agent_host.invocation.hosted_memory import HostedMemory

from ..capabilities.reads import memory_hits
from ..interactions.external_mcp_bridge import HostExternalMcpBridge


def standing_context(
    bridge: HostExternalMcpBridge, shared_memory: Path
) -> Callable[[UUID], HostedMemory]:
    def ancestors(agent: UUID) -> tuple[tuple[AncestorRow, Path | None], ...]:
        chain = bridge.capabilities.ancestor_chain(agent)
        workspaces = bridge.capabilities.ancestor_workspaces(chain)
        return tuple((row, workspaces.get(row.uuid)) for row in chain)

    async def search(
        query: str,
        *,
        k: int,
        exclude: tuple[str, ...],
        context_blocks: tuple[MemoryContextBlock, ...],
        deadline_s: float,
    ) -> tuple[MemoryHit, ...]:
        rows = await bridge.capabilities.memory_search(
            query,
            k=k,
            purpose="recall",
            exclude=exclude,
            context_blocks=context_blocks,
            deadline_s=deadline_s,
        )
        return memory_hits(rows, k=k)

    def context(agent: UUID) -> HostedMemory:
        return HostedMemory(
            bridge.local_node,
            shared_memory,
            partial(ancestors, agent),
            search,
        )

    return context
