from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass

from pydantic import ValidationError

from base.cluster.authority.peer_contract.trust import PeerContractError
from base.host.net.peer_exchange import PeerHTTPStatusError
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from .contracts import (
    HOST_SCHEDULES_PEER_PATH,
    JSON_MEDIA,
    HostSchedulePeerRequest,
    HostSchedulesSnapshot,
    RouteAnswer,
    json_reply,
)

_PEER_REQUEST_LIMIT = 16_384
_PEER_REPLY_LIMIT = 1 << 20
PEER_QUERY_TIMEOUT_S = 5.0


@dataclass(frozen=True, slots=True)
class HostSchedulesPeer:
    node: str
    endpoints: frozenset[str]
    exchange: AgentMessagePeerExchange
    handle_local: Callable[[HostSchedulePeerRequest], Coroutine[object, object, RouteAnswer]]

    def route_spec(
        self,
    ) -> tuple[str, Callable[[bytes], Coroutine[object, object, RouteAnswer]], int]:
        return HOST_SCHEDULES_PEER_PATH, self.receive, _PEER_REQUEST_LIMIT

    async def list_schedules(self, node: str) -> HostSchedulesSnapshot | None:
        if node not in self.endpoints:
            return None
        payload = HostSchedulePeerRequest(action="list").model_dump_json().encode()
        try:
            async with asyncio.timeout(PEER_QUERY_TIMEOUT_S):
                raw = await self.exchange.post_peer(
                    node, HOST_SCHEDULES_PEER_PATH, payload, limit=_PEER_REPLY_LIMIT
                )
            snapshot = HostSchedulesSnapshot.model_validate_json(raw)
            if (
                snapshot.unavailable_nodes
                or any(entry.host != node for entry in snapshot.schedules)
                or any(issue.host != node for issue in snapshot.unavailable_scopes)
            ):
                raise PeerContractError("Schedules reply names an unexpected host")
        except (OSError, ValueError, TimeoutError):
            return None
        return snapshot

    async def forward(self, node: str, request: HostSchedulePeerRequest) -> RouteAnswer:
        if node not in self.endpoints:
            return json_reply(503, {"error": f"host {node!r} is unreachable"})
        payload = request.model_dump_json().encode()
        try:
            async with asyncio.timeout(PEER_QUERY_TIMEOUT_S):
                raw = await self.exchange.post_peer(
                    node, HOST_SCHEDULES_PEER_PATH, payload, limit=_PEER_REPLY_LIMIT
                )
        except PeerHTTPStatusError as exc:
            if exc.status in {400, 404, 409, 413}:
                return json_reply(
                    exc.status, {"error": f"remote schedule request failed ({exc.status})"}
                )
            return json_reply(503, {"error": f"host {node!r} is unreachable"})
        except (OSError, ValueError, TimeoutError):
            return json_reply(503, {"error": f"host {node!r} is unreachable"})
        return 200, raw, JSON_MEDIA

    async def receive(self, raw: bytes) -> RouteAnswer:
        if len(raw) > _PEER_REQUEST_LIMIT:
            return json_reply(413, {"error": "schedule request exceeds its limit"})
        try:
            request = HostSchedulePeerRequest.model_validate_json(raw)
        except ValidationError:
            return json_reply(400, {"error": "invalid host schedule peer request"})
        if request.target is not None and request.target.host != self.node:
            return json_reply(400, {"error": "schedule request targets another host"})
        return await self.handle_local(request)
