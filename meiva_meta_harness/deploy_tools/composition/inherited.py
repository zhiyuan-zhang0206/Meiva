# meiva:note
# The composition of the Host's inherited memory: the walker that answers for this Host's Agents
# and crosses to the Host that holds an ancestor above them, the service a context window and a
# turn start read, and the peer route other Hosts ask for their Agents' ancestor layers.
# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
from __future__ import annotations

from pathlib import Path
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import fresh_agent
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.inherited_memory import (
    InheritedMemory,
    InheritedMemoryLink,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.standing_context import (
    standing_context,
)
from meiva_meta_harness.agent_host.invocation.provider.prompt_settings import AgentProfile
from meiva_meta_harness.fleet.ancestors import HostAncestorsPeer
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.fleet.runtime import PeerWorker


def compose_inherited_memory(
    process: HostProcess,
    peer: PeerWorker | None,
    harness: RuntimeHarnesses,
    writes: HostLocalWrites,
    sdk: HostSDKServer,
    mcp_bridge: HostExternalMcpBridge,
    shared_memory: Path,
    inherited_link: InheritedMemoryLink,
) -> tuple[InheritedMemory, PeerRoute]:
    """The inherited-memory service and its peer route, built once the MCP bridge can answer
    this Host's own ancestors."""

    def agent_profile(agent: UUID) -> AgentProfile | None:
        meiva_profile = process.meiva_harness.configs.get(agent)
        return meiva_profile if meiva_profile is not None else harness.settings.get(agent)

    walker = HostAncestorsPeer(
        process.config.node,
        frozenset() if peer is None else frozenset(peer.endpoints or {}),
        None if peer is None else peer.exchange,
        mcp_bridge.capabilities.ancestor_layers,
    )
    inherited = InheritedMemory(
        walker=walker,
        profile=agent_profile,
        writes=writes,
        mint=lambda: str(fresh_agent(process.clock)),
    )
    inherited_link.service = inherited
    sdk.register_external_bridge(mcp_bridge)
    harness.standing_context = standing_context(mcp_bridge, shared_memory, inherited.ancestors_of)
    path, handler, limit = walker.route_spec()
    return inherited, PeerRoute(path, handler, limit)
