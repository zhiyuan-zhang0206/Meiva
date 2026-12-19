# meiva:note
# An operator action addressed by Agent alone, answered wherever that Agent lives now. The caller
# names no node; the host resolves it, so a client (the CLI, a script) never reads a roster to
# find it:
#
# - an Agent another node hosts is relayed to its host by `forward` (the operator relay, which
#   finds the host in the peer directory and refreshes it once on `not_home`);
# - a local Agent (its registry `host_node` is this node) is served here, authorized the way the
#   scoped route authorizes it (`local_host_scope`).
#
# The capability table's operator binding row owns the action, strict request model and
# placement; this helper applies that routing rule without a second action/model list.

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel

from base.agents.incarnation.identity import parse_agent_uuid
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites

from ...capabilities.operator.capability import operator_payload, operator_request_agent
from ...capabilities.operator.contracts import operator_json
from ...capabilities.operator.table import OperatorBinding
from ...peer.operator_relay import NOT_HOSTED_HERE, ApplyOperator, local_host_scope
from ...peer.operator_wire import OperatorAction

type JSONAnswer = tuple[int, bytes, str]
type Forward = Callable[[OperatorAction, UUID, bytes], Awaitable[JSONAnswer | None]]


@dataclass(frozen=True, slots=True)
class CurrentPlacement:
    writes: HostLocalWrites
    apply: ApplyOperator
    require_agent: Callable[[UUID], UUID]
    forward: Forward | None

    def route(self, binding: OperatorBinding) -> Callable[[bytes], Awaitable[JSONAnswer]]:
        if binding.action is None:
            raise ValueError("A current-placement operator binding needs a wire action")
        return self._route(binding.action, binding.request)

    def route_legacy(
        self, action: OperatorAction, model: type[BaseModel]
    ) -> Callable[[bytes], Awaitable[JSONAnswer]]:
        return self._route(action, model)

    def _route(
        self, action: OperatorAction, model: type[BaseModel]
    ) -> Callable[[bytes], Awaitable[JSONAnswer]]:
        async def call(body: bytes) -> JSONAnswer:
            request = model.model_validate_json(body)
            target = operator_request_agent(request)
            if target is None:
                raise ValueError(f"operator {action} names no Agent")
            agent = parse_agent_uuid(target)
            raw = operator_payload(request)
            if self.forward is not None:
                relayed = await self.forward(action, agent, raw)
                if relayed is not None:
                    return relayed
            return await self._apply_here(action, agent, raw)

        return call

    async def _apply_here(self, action: OperatorAction, agent: UUID, raw: bytes) -> JSONAnswer:
        _ = self.require_agent(agent)
        local = self.writes.node.local_node
        hosted = await asyncio.to_thread(lambda: list(self.writes.read_roster_placements((agent,))))
        if not hosted:
            return operator_json(404, {"error": NOT_HOSTED_HERE})
        return await self.apply(
            action,
            agent,
            raw,
            local_host_scope(local),
        )
