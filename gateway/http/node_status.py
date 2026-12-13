# meiva:link gateway/docs/entry-points.md

import asyncio
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict

from gateway.http.frozen_chat import FrozenChatStore

type ReadState = Literal["responding", "degraded", "unavailable", "unverified"]
type ServiceName = Literal["entry_gateway", "archive_owner_peer", "local_agent_owner"]

_PROBE_TIMEOUT_S = 2
_HEALTH_MAX_BYTES = 4096
_NO_CACHE = {"Cache-Control": "no-store"}


class _Service(BaseModel):
    service: ServiceName
    state: ReadState
    observed_at: AwareDatetime | None


class _Node(BaseModel):
    node: str
    state: ReadState
    observed_at: AwareDatetime | None
    services: tuple[_Service, ...]
    agent_count: None = None
    up_since_at: None = None


class NodeStatusSnapshot(BaseModel):
    scope: Literal["frozen_chat_nodes"] = "frozen_chat_nodes"
    observed_at: AwareDatetime
    nodes: tuple[_Node, ...]
    full_cluster_status: Literal["unavailable"] = "unavailable"


class _HealthProof(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)
    name: str
    home: str
    status: Literal["ok", "degraded"]


class NodeStatusPeer(Protocol):
    @property
    def node(self) -> str: ...

    def can_probe_status(self, node: str) -> bool: ...

    async def probe_status(self, node: str) -> None: ...


def node_status_router(
    chat: FrozenChatStore,
    authenticate: Callable[..., None],
    peer: NodeStatusPeer | None,
    owner: httpx.AsyncClient,
    owner_home: Path | None,
    clock: Callable[[], datetime],
) -> APIRouter:
    router = APIRouter(prefix="/api/node", dependencies=[Depends(authenticate)])

    @router.get("/status")
    async def status(request: Request) -> Response:
        if request.query_params.multi_items() != [("manifest_sha256", chat.manifest_sha256)]:
            raise HTTPException(
                409, "Frozen Chat changed. Reload the Chat history.", headers=_NO_CACHE
            )
        observations = await asyncio.gather(
            *(_observe(node, peer, owner, owner_home, clock) for node in sorted(chat.owners))
        )
        result = NodeStatusSnapshot(observed_at=clock(), nodes=tuple(observations))
        return Response(result.model_dump_json(), media_type="application/json", headers=_NO_CACHE)

    return router


async def _observe(
    node: str,
    peer: NodeStatusPeer | None,
    owner: httpx.AsyncClient,
    owner_home: Path | None,
    clock: Callable[[], datetime],
) -> _Node:
    if peer is not None and node == peer.node:
        gateway = _Service(service="entry_gateway", state="responding", observed_at=clock())
        local = await _observe_local_owner(owner, owner_home, clock)
        return _Node(
            node=node,
            state=gateway.state,
            observed_at=gateway.observed_at,
            services=(gateway, local),
        )
    remote = await _observe_remote(node, peer, clock)
    return _Node(node=node, state=remote.state, observed_at=remote.observed_at, services=(remote,))


async def _observe_remote(
    node: str, peer: NodeStatusPeer | None, clock: Callable[[], datetime]
) -> _Service:
    state: ReadState = "unverified"
    if peer is not None and peer.can_probe_status(node):
        try:
            async with asyncio.timeout(_PROBE_TIMEOUT_S):
                await peer.probe_status(node)
            state = "responding"
        except (OSError, ValueError):
            state = "unavailable"
    return _Service(
        service="archive_owner_peer",
        state=state,
        observed_at=None if state == "unverified" else clock(),
    )


async def _observe_local_owner(
    owner: httpx.AsyncClient, owner_home: Path | None, clock: Callable[[], datetime]
) -> _Service:
    if owner_home is None:
        return _Service(service="local_agent_owner", state="unverified", observed_at=None)
    endpoint = owner.base_url.copy_with(path="/healthz")
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT_S), owner.stream("GET", endpoint) as response:
            state = await read_owner_health(response, owner_home)
    except (OSError, ValueError, httpx.RequestError):
        state = "unavailable"
    return _Service(service="local_agent_owner", state=state, observed_at=clock())


async def read_owner_health(response: httpx.Response, owner_home: Path) -> ReadState:
    media_types = response.headers.get_list("content-type")
    if (
        response.status_code not in (200, 503)
        or len(media_types) != 1
        or media_types[0].partition(";")[0] != "application/json"
    ):
        return "unavailable"
    data = bytearray()
    async for fragment in response.aiter_bytes():
        if len(data) + len(fragment) > _HEALTH_MAX_BYTES:
            return "unavailable"
        data.extend(fragment)
    proof = _HealthProof.model_validate_json(data)
    if proof.name != "agent_host" or proof.home != str(owner_home):
        return "unavailable"
    if (response.status_code, proof.status) == (200, "ok"):
        return "responding"
    if (response.status_code, proof.status) == (503, "degraded"):
        return "degraded"
    return "unavailable"
