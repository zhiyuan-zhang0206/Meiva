"""Wire the Local model, user administration and daemon to Host identity authority."""

import asyncio
from collections.abc import Callable, Mapping
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from base.api_contracts.external_bridge.wire import BridgeBinding
from base.host.net.auth import verify_bearer_digest
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError, bridge_hint_key
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.contracts.routes import (
    BRIDGE_ADMIN_CLIENTS,
    BRIDGE_ADMIN_GRANTS,
    BRIDGE_ADMIN_REVOKE,
)
from meiva_meta_harness.browser_http.external_mcp import (
    EventHub,
    LocalMcpPrincipal,
    McpService,
    create_local_mcp_router,
)
from meiva_meta_harness.browser_http.external_mcp.protocol import (
    ClusterMcpBackend,
    McpTool,
    McpToolContext,
)

from ...capabilities.bindings import local_mcp_tools
from ...capabilities.service import HostCapabilityService
from ...host_db.bridge_contracts import (
    BridgeClaim,
    BridgeClaimResult,
    BridgeClientCredentials,
    BridgeGrant,
    IssueBridgeGrant,
    ProvisionBridgeClient,
    RevokeBridgeBinding,
)
from ...host_db.bridge_identity import BridgeIdentityError, BridgeIdentityStore
from ..bridge_daemon.service import HostBridgeProtocol


def _call_identity[T, **P](function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    try:
        return function(*args, **kwargs)
    except BridgeIdentityError as exc:
        raise BridgeRequestError(exc.status, exc.code, str(exc)) from exc


def _admin_router(
    store: BridgeIdentityStore,
    gateway_digest: str,
    changed: Callable[[UUID], None],
    *,
    ensure_workspace: Callable[[UUID], Path] | None = None,
    register_workspace: Callable[[UUID, Path], None] | None = None,
) -> APIRouter:
    async def require_user(request: Request) -> None:
        if not verify_bearer_digest(request.headers.get("authorization"), (gateway_digest,)):
            raise HTTPException(401, "Bridge administration requires user authorization")

    router = APIRouter(dependencies=[Depends(require_user)])

    @router.post(BRIDGE_ADMIN_CLIENTS)
    async def provision(body: ProvisionBridgeClient, response: Response) -> BridgeClientCredentials:
        response.headers["Cache-Control"] = "no-store"
        try:
            agent: UUID | None = None
            workspace: Path | None = None
            if ensure_workspace is not None:
                agent = await asyncio.to_thread(store.require_provisioned, body.agent_uuid)
                workspace = await asyncio.to_thread(ensure_workspace, agent)
            credentials = await asyncio.to_thread(store.provision, body)
        except BridgeIdentityError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(503, str(exc)) from exc
        if register_workspace is not None and agent is not None and workspace is not None:
            register_workspace(agent, workspace)
        return credentials

    @router.post(BRIDGE_ADMIN_GRANTS)
    async def grant(body: IssueBridgeGrant, response: Response) -> BridgeGrant:
        response.headers["Cache-Control"] = "no-store"
        try:
            return await asyncio.to_thread(store.issue, body)
        except BridgeIdentityError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @router.post(BRIDGE_ADMIN_REVOKE, status_code=204)
    async def revoke(body: RevokeBridgeBinding) -> Response:
        try:
            agent = await asyncio.to_thread(store.revoke, body.binding_id)
        except BridgeIdentityError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        changed(agent)
        return Response(status_code=204)

    return router


def _local_router(
    store: BridgeIdentityStore,
    backend: ClusterMcpBackend,
    capabilities: HostCapabilityService,
    bridge_service: HostBridgeProtocol,
    *,
    workspaces: Mapping[UUID, Path] | None = None,
) -> APIRouter:
    async def authenticate(authorization: str | None) -> LocalMcpPrincipal | None:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.casefold() != "bearer" or not token:
            return None
        identity = await asyncio.to_thread(store.local_principal, token)
        return None if identity is None else LocalMcpPrincipal(*identity)

    async def active(principal: LocalMcpPrincipal) -> bool:
        try:
            await asyncio.to_thread(
                store.require_active, principal.client_id, UUID(principal.agent_uuid)
            )
        except PermissionError:
            return False
        return True

    async def claim(request: BridgeClaim, context: McpToolContext) -> BridgeClaimResult:
        if context.local_principal is None:
            raise PermissionError("Claim identity requires a Local model principal")
        result, created = await asyncio.to_thread(
            store.claim_with_status, context.local_principal.client_id, request
        )
        if created:
            bridge_service.clear_background(
                result.agent_uuid, keep=(result.binding_id, result.generation)
            )
            await capabilities.apply_claim_label(result.agent_uuid, request.label)
        workspace = None if workspaces is None else workspaces.get(result.agent_uuid)
        if workspace is not None:
            return result.model_copy(update={"workspace": str(workspace)})
        return result

    claim_tool = McpTool.bind(
        "claim_identity",
        (
            "Claim this pre-provisioned Agent using a Host grant for the selected native session, "
            "setting its required non-empty label and returning the binding and its Host-managed "
            "workspace path when provisioned."
        ),
        BridgeClaim,
        BridgeClaimResult,
        claim,
    )
    service = McpService(
        backend,
        tools=local_mcp_tools(capabilities, claim_tool),
        require_active_local=active,
    )
    return create_local_mcp_router(
        service, authenticate=authenticate, mint_secret=store.mint_secret
    )


def bridge_routes(
    store: BridgeIdentityStore,
    *,
    backend: ClusterMcpBackend,
    capabilities: HostCapabilityService,
    gateway_digest: str,
    service: HostBridgeProtocol,
    hub: EventHub,
    notify: Callable[[UUID], None],
    workspaces: Mapping[UUID, Path] | None = None,
    ensure_workspace: Callable[[UUID], Path] | None = None,
    register_workspace: Callable[[UUID, Path], None] | None = None,
) -> APIRouter:
    def changed(agent: UUID) -> None:
        service.clear_background(agent)
        hub.nudge(bridge_hint_key(agent))
        notify(agent)

    router = APIRouter()
    router.include_router(
        _admin_router(
            store,
            gateway_digest,
            changed,
            ensure_workspace=ensure_workspace,
            register_workspace=register_workspace,
        )
    )
    router.include_router(
        _local_router(store, backend, capabilities, service, workspaces=workspaces)
    )
    router.include_router(create_bridge_router(service, hub))
    return router


def daemon_credentials(
    store: BridgeIdentityStore,
) -> tuple[Callable[[str], str], Callable[[BridgeBinding, str, str], None]]:
    def authenticate(token: str) -> str:
        return _call_identity(store.daemon_principal, token)

    def authorize(binding: BridgeBinding, client: str, pairing: str) -> None:
        _call_identity(store.authorize, binding, client, pairing)

    return authenticate, authorize
