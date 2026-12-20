from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from typing import Self

from pydantic import ValidationError, model_validator

from meiva_meta_harness.agent_host.invocation.host_schedules.contracts import (
    HOST_SCHEDULES_PEER_PATH,
    JSON_MEDIA,
    HostSchedulePeerEnvelope,
    HostSchedulePeerRequest,
    HostSchedulesSnapshot,
    RouteAnswer,
    error_reply,
    validate_peer_reply,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.service import HostSchedulesService
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.pull import pull
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply, PeerHTTPStatusError
from meiva_meta_harness.host.net.read_snapshot import PeerRead

_PEER_REQUEST_LIMIT = 16_384
_PEER_REPLY_LIMIT = 1 << 20
PEER_QUERY_TIMEOUT_S = 5.0


class PeerSchedulesSnapshot(HostSchedulesSnapshot):
    node: str

    @model_validator(mode="after")
    def local_only(self) -> Self:
        if (
            self.unavailable_hosts
            or any(entry.host != self.node for entry in self.schedules)
            or any(issue.host != self.node for issue in self.unavailable_scopes)
        ):
            raise ValueError("Schedules reply contains nonlocal data")
        return self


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

    async def list_schedules(self, nodes: frozenset[str]) -> PeerRead[HostSchedulesSnapshot]:
        payload = (
            HostSchedulePeerEnvelope(action="list", sender_host=self.node)
            .model_dump_json()
            .encode()
        )
        snapshot = await pull(
            self.exchange,
            nodes,
            HOST_SCHEDULES_PEER_PATH,
            payload,
            PeerSchedulesSnapshot.model_validate_json,
            limit=_PEER_REPLY_LIMIT,
        )
        return PeerRead(dict(snapshot.replies), snapshot.unavailable_hosts)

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
        status, body, media = await self.handle_local(request)
        if request.action == "list" and status == 200:
            snapshot = HostSchedulesSnapshot.model_validate_json(body)
            reply = (
                PeerSchedulesSnapshot(
                    node=self.node,
                    observed_at=snapshot.observed_at,
                    schedules=snapshot.schedules,
                    unavailable_hosts=snapshot.unavailable_hosts,
                    unavailable_scopes=snapshot.unavailable_scopes,
                )
                .model_dump_json()
                .encode()
            )
            return status, reply, media
        return status, body, media


def bind_schedule_peers(
    local: HostSchedulesService,
    exchange: AgentMessagePeerExchange,
    endpoints: frozenset[str],
) -> tuple[HostSchedulesService, HostSchedulesPeer]:
    peer = HostSchedulesPeer(local.node, endpoints, exchange, local.execute_local)
    return replace(local, peer=peer), peer
