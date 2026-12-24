"""Wire local model sessions, binding revocation and the Bridge to Host identity authority."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import BridgeBinding
from base.host.net.auth import verify_bearer_digest
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError, bridge_hint_key
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.contracts.routes import BRIDGE_ADMIN_REVOKE
from meiva_meta_harness.browser_http.external_mcp import (
    BRIDGED_CHROME_RULE,
    EventHub,
    McpService,
    create_local_mcp_router,
)
from meiva_meta_harness.browser_http.external_mcp.protocol import (
    ClusterMcpBackend,
    McpTool,
    McpToolContext,
)

from ...birth import ManagedBirthService
from ...capabilities.bindings import local_mcp_tools
from ...capabilities.service import HostCapabilityService
from ...host_db.bridge_contracts import BridgeClaim, BridgeClaimResult, RevokeBridgeBinding
from ...host_db.bridge_identity import BridgeIdentityError, BridgeIdentityStore
from ..bridge_daemon.service import HostBridgeProtocol
from .chrome_tools import SharedChromeTools

type ClaimIdentity = Callable[[BridgeClaim], Awaitable[BridgeClaimResult]]


def _call_identity[T, **P](function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    try:
        return function(*args, **kwargs)
    except BridgeIdentityError as exc:
        raise BridgeRequestError(exc.status, exc.code, str(exc)) from exc


def _admin_router(
    store: BridgeIdentityStore, gateway_digest: str, changed: Callable[[UUID], None]
) -> APIRouter:
    async def require_user(request: Request) -> None:
        if not verify_bearer_digest(request.headers.get("authorization"), (gateway_digest,)):
            raise HTTPException(401, "Bridge administration requires user authorization")

    router = APIRouter(dependencies=[Depends(require_user)])

    @router.post(BRIDGE_ADMIN_REVOKE, status_code=204)
    async def revoke(body: RevokeBridgeBinding) -> Response:
        try:
            agent = await asyncio.to_thread(store.revoke, body.binding_id)
        except BridgeIdentityError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        changed(agent)
        return Response(status_code=204)

    return router


def session_claims(
    store: BridgeIdentityStore,
    births: ManagedBirthService | None,
    *,
    alias_for: Callable[[UUID], int | None],
    workspaces: Mapping[UUID, Path],
    loaded: Callable[[UUID], bool],
    notify: Callable[[UUID], None],
) -> ClaimIdentity:
    """The whole of joining the fleet: a session's first claim creates its Agent and binds it."""

    async def claim(request: BridgeClaim) -> BridgeClaimResult:
        def claimed() -> UUID | None:
            held = store.claimed(request)
            return None if held is None else held.agent_uuid

        if births is None:
            raise ValueError("This host is not configured to create Agents")
        agent, created = await births.claim_session(
            harness=Harness(request.provider),
            label=request.label,
            claimed=claimed,
            bind=lambda conn, born: store.bind(conn, born, request),
        )
        binding = await asyncio.to_thread(store.active_binding, agent)
        workspace = workspaces.get(agent)
        if binding is None or workspace is None or not loaded(agent):
            raise RuntimeError(
                "This session has its Agent, but the Host has not loaded it; it loads when the Host restarts"
            )
        if created:
            notify(agent)
        return BridgeClaimResult.model_validate(
            {
                **binding.model_dump(),
                "agent_alias": alias_for(agent),
                "workspace": str(workspace),
                "instructions": BRIDGED_CHROME_RULE,
            }
        )

    return claim


def _claim_tool(claim: ClaimIdentity) -> McpTool:
    async def call(request: BridgeClaim, _context: McpToolContext) -> BridgeClaimResult:
        return await claim(request)

    return McpTool.bind(
        "claim_identity",
        (
            "Join the Meiva fleet as this session. The first claim creates your Agent and binds "
            "it to this session; repeating it returns the same Agent. Pass the returned "
            "agent_uuid as `caller` on every other call that acts as you."
        ),
        BridgeClaim,
        BridgeClaimResult,
        call,
    )


def bridge_routes(
    store: BridgeIdentityStore,
    *,
    claim: ClaimIdentity,
    backend: ClusterMcpBackend,
    capabilities: HostCapabilityService,
    gateway_digest: str,
    service: HostBridgeProtocol,
    hub: EventHub,
    notify: Callable[[UUID], None],
    chrome_socket: Path | None = None,
) -> APIRouter:
    """The routes of this computer only; `chrome_socket` adds the shared Chrome to its MCP."""

    def changed(agent: UUID) -> None:
        hub.nudge(bridge_hint_key(agent))
        notify(agent)

    async def admits(token: str) -> bool:
        return await asyncio.to_thread(store.admits, token)

    async def require_claimed(caller: str) -> None:
        await asyncio.to_thread(store.require_active, UUID(caller))

    local = McpService(
        backend,
        tools=local_mcp_tools(capabilities, _claim_tool(claim)),
        require_claimed=require_claimed,
        local_tools=None if chrome_socket is None else SharedChromeTools(chrome_socket),
    )
    router = APIRouter()
    router.include_router(_admin_router(store, gateway_digest, changed))
    router.include_router(create_local_mcp_router(local, admits=admits))
    router.include_router(create_bridge_router(service, hub))
    return router


def bridge_credentials(
    store: BridgeIdentityStore,
) -> tuple[Callable[[str], None], Callable[[BridgeBinding], None]]:
    def authenticate(token: str) -> None:
        _call_identity(store.require_token, token)

    def authorize(binding: BridgeBinding) -> None:
        _call_identity(store.authorize, binding)

    return authenticate, authorize
