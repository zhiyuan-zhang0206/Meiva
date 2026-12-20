from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass

from pydantic import ValidationError

from base.cluster.authority.peer_contract.trust import PeerContractError
from base.host.net.peer_exchange import PeerErrorReply, PeerHTTPStatusError
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

from .contracts import (
    HOST_SCHEDULES_PEER_PATH,
    JSON_MEDIA,
    HostSchedulePeerEnvelope,
    HostSchedulePeerRequest,
    HostSchedulesSnapshot,
    RouteAnswer,
    error_reply,
    validate_peer_reply,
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
        payload = (
            HostSchedulePeerEnvelope(action="list", sender_host=self.node)
            .model_dump_json()
            .encode()
        )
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
            return error_reply(503, f"host {node!r} is unreachable")
        payload = (
            HostSchedulePeerEnvelope(
                action=request.action,
                target=request.target,
                limit=request.limit,
                lines=request.lines,
                sender_host=self.node,
            )
            .model_dump_json()
            .encode()
        )
        try:
            async with asyncio.timeout(PEER_QUERY_TIMEOUT_S):
                raw = await self.exchange.post_peer(
                    node, HOST_SCHEDULES_PEER_PATH, payload, limit=_PEER_REPLY_LIMIT
                )
        except PeerHTTPStatusError as exc:
            try:
                _ = PeerErrorReply.model_validate_json(exc.body)
            except ValueError:
                return error_reply(503, f"host {node!r} is unreachable")
            return exc.status, exc.body, JSON_MEDIA
        except (OSError, ValueError, TimeoutError):
            return error_reply(503, f"host {node!r} is unreachable")
        try:
            body = validate_peer_reply(request.action, raw, node=node)
        except ValueError:
            return error_reply(503, f"host {node!r} returned an invalid schedule reply")
        return 200, body, JSON_MEDIA

    async def receive(self, raw: bytes) -> RouteAnswer:
        if len(raw) > _PEER_REQUEST_LIMIT:
            return error_reply(413, "schedule request exceeds its limit")
        try:
            request = HostSchedulePeerEnvelope.model_validate_json(raw)
        except ValidationError:
            return error_reply(400, "invalid host schedule peer request")
        if request.sender_host == self.node or request.sender_host not in self.endpoints:
            return error_reply(403, "schedule sender is not another known host")
        if request.target is not None and request.target.host != self.node:
            return error_reply(400, "schedule request targets another host")
        return await self.handle_local(request)
