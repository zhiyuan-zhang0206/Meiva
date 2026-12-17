# meiva:note
# An operator action addressed by Agent alone, answered wherever that Agent lives now. The caller
# names no node and no placement generation; the host resolves both, so a client (the CLI, a
# script) never reads a roster to find them:
#
# - an External MCP Agent answers from the bridge;
# - an Agent another node hosts is relayed to its owner by `forward` (the operator relay, which
#   finds the owner and its current generation in the peer directory);
# - a local Agent is served at its current local placement generation, authorized the way the
#   scoped route authorizes it (`placement_scope`).
#
# Callers that pin a generation (an open Chat view, which must not act on a newer placement) keep
# `/host-local/operator-scoped`. Any action `apply` serves can be routed this way.

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from base.agents.incarnation.identity import parse_agent_uuid
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from ..peer.operator_relay import placement_scope
from ..peer.operator_wire import OperatorAction
from .external_http import ExternalHttpBridge, handle_external_http_action
from .operator_contracts import OperatorAgentTarget, operator_json

type JSONAnswer = tuple[int, bytes, str]
type Forward = Callable[[OperatorAction, UUID, bytes], Awaitable[JSONAnswer | None]]
type Apply = Callable[[OperatorAction, UUID, int, bytes, HostScopeCheck], Awaitable[JSONAnswer]]


@dataclass(frozen=True, slots=True)
class CurrentPlacement:
    writes: HostLocalWrites
    apply: Apply
    require_agent: Callable[[UUID], UUID]
    external_bridge: ExternalHttpBridge | None
    forward: Forward | None

    def route(
        self, action: OperatorAction, model: type[OperatorAgentTarget]
    ) -> Callable[[bytes], Awaitable[JSONAnswer]]:
        async def call(body: bytes) -> JSONAnswer:
            request = model.model_validate_json(body)
            agent = parse_agent_uuid(request.agent)
            raw = request.model_dump_json(exclude_unset=True).encode()
            external = await handle_external_http_action(self.external_bridge, action, agent, raw)
            if external is not None:
                return external
            if self.forward is not None:
                relayed = await self.forward(action, agent, raw)
                if relayed is not None:
                    return relayed
            return await self._apply_here(action, agent, raw)

        return call

    async def _apply_here(self, action: OperatorAction, agent: UUID, raw: bytes) -> JSONAnswer:
        _ = self.require_agent(agent)
        local = self.writes.node.local_node
        placements = await asyncio.to_thread(
            lambda: list(self.writes.read_roster_placements((agent,)))
        )
        current = [p.generation for p in placements if p.host_node == local]
        if not current:
            return operator_json(404, {"error": "agent is not hosted on this node"})
        generation = current[0]
        return await self.apply(
            action, agent, generation, raw, placement_scope(local, local, generation)
        )
