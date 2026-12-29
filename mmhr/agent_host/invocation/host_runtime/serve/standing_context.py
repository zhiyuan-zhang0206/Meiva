from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from uuid import UUID

from base.api_contracts.host.capabilities.host_capability_wire import MemoryHit
from base.api_contracts.host.capabilities.memory_search import MemoryContextBlock
from mmhr.agent_host.invocation.hosted_memory import AncestorChain, HostedMemory

from ..capabilities.reads import memory_hits
from ..interactions.external_mcp_bridge import HostExternalMcpBridge


def standing_context(
    bridge: HostExternalMcpBridge,
    shared_memory: Path,
    ancestors_of: Callable[[UUID], Awaitable[AncestorChain]],
) -> Callable[[UUID], HostedMemory]:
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
            partial(ancestors_of, agent),
            search,
        )

    return context
