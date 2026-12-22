# meiva:note
# A user action addressed by Agent alone, answered wherever that Agent lives now. The caller
# names no node; the host resolves it, so a client (the CLI, a script) never reads a roster to
# find it:
#
# - an Agent another node hosts is relayed to its host by `forward` (the user relay, which
#   finds the host in the peer directory and refreshes it once on `not_home`);
# - a local Agent (its registry `host_node` is this node) is served here, authorized the way the
#   scoped route authorizes it (`local_host_scope`).
#
# The capability table's user binding row owns the action, strict request model and
# placement; this helper applies that routing rule without a second action/model list.

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel

from base.api_contracts.identity import parse_agent_uuid
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.scope import (
    ApplyUser,
    local_host_scope,
)
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction

from ...capabilities.user.capability import user_payload, user_request_agent
from ...capabilities.user.contracts import user_json
from ...capabilities.user.table import UserBinding

NOT_HOSTED_HERE = "agent is not hosted on this node"

type JSONAnswer = tuple[int, bytes, str]
type Forward = Callable[[UserAction, UUID, bytes], Awaitable[JSONAnswer | None]]


@dataclass(frozen=True, slots=True)
class CurrentPlacement:
    writes: HostLocalWrites
    apply: ApplyUser
    require_agent: Callable[[UUID], UUID]
    forward: Forward | None

    def route(self, binding: UserBinding) -> Callable[[bytes], Awaitable[JSONAnswer]]:
        if binding.action is None:
            raise ValueError("A current-placement user binding needs a wire action")
        return self._route(binding.action, binding.request)

    def route_action(
        self, action: UserAction, model: type[BaseModel]
    ) -> Callable[[bytes], Awaitable[JSONAnswer]]:
        return self._route(action, model)

    def _route(
        self, action: UserAction, model: type[BaseModel]
    ) -> Callable[[bytes], Awaitable[JSONAnswer]]:
        async def call(body: bytes) -> JSONAnswer:
            request = model.model_validate_json(body)
            target = user_request_agent(request)
            if target is None:
                raise ValueError(f"user {action} names no Agent")
            agent = parse_agent_uuid(target)
            raw = user_payload(request)
            if self.forward is not None:
                relayed = await self.forward(action, agent, raw)
                if relayed is not None:
                    return relayed
            return await self._apply_here(action, agent, raw)

        return call

    async def _apply_here(self, action: UserAction, agent: UUID, raw: bytes) -> JSONAnswer:
        _ = self.require_agent(agent)
        local = self.writes.node.local_node
        hosted = await asyncio.to_thread(lambda: list(self.writes.read_roster_placements((agent,))))
        if not hosted:
            return user_json(404, {"error": NOT_HOSTED_HERE})
        return await self.apply(
            action,
            agent,
            raw,
            local_host_scope(local),
        )
