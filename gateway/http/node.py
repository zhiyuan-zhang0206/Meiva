import argparse
import hashlib
import os
import re
import stat
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from secrets import token_hex
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import UUID7, BaseModel, ConfigDict, Field

from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias
from base.host.net.auth import bearer_header, verify_bearer_digest
from gateway.http.frozen_chat import (
    FrozenChatArguments,
    FrozenChatRelay,
    FrozenChatStore,
    frozen_chat_arguments,
    frozen_chat_router,
    load_frozen_chat,
)
from gateway.http.frozen_chat_peer import FrozenChatPeer
from gateway.http.frozen_context import (
    FrozenContextArguments,
    FrozenContextRelay,
    FrozenContextStore,
    frozen_context_arguments,
    frozen_context_router,
    load_frozen_context,
)
from gateway.http.live_chat import stream_live_chat
from gateway.http.live_labels import LiveChatLabels
from gateway.http.node_status import NodeStatusPeer, node_status_router
from gateway.http.node_usage import (
    FrozenUsageArguments,
    FrozenUsageStore,
    frozen_usage_arguments,
    frozen_usage_router,
    load_frozen_usage,
)


class InboxSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1)]
    content: Annotated[str, Field(min_length=1)]


class CancelSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    generation: Annotated[int, Field(ge=0, le=MAX_SEQ)]


def _read_token(home: Path, file: Path) -> str:
    path = home / file
    if not path.resolve(strict=True).is_relative_to(home):
        raise ValueError("Node gateway token files must be under the configured home")
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
        raise ValueError("Node gateway token files must be regular files with mode 0600")
    with path.open(encoding="ascii") as stream:
        token = stream.read(257).strip()
        if stream.read(1) or re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token) is None:
            raise ValueError("Node gateway tokens must contain 32 to 256 URL-safe characters")
    return token


def _owner_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or parsed.port < 1
        or parsed.netloc != f"127.0.0.1:{parsed.port}"
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Owner endpoint must be a loopback HTTP origin with an explicit port")
    return f"http://{parsed.netloc}/owner-local/"


type CallOwner = Callable[[str, dict[str, object]], Awaitable[Response]]
type RequestedGeneration = Annotated[int | None, Query(ge=0, le=MAX_SEQ)]


def _agent_routes(authenticate: Callable[..., None], call_owner: CallOwner) -> APIRouter:
    router = APIRouter(prefix="/api/node/agents", dependencies=[Depends(authenticate)])

    async def invoke(
        action: Literal["send", "cancel", "timeline"],
        agent: UUID7,
        generation: int | None,
        values: dict[str, object],
    ) -> Response:
        payload = {**values, "agent": str(agent)}
        if generation is None:
            return await call_owner("inbox" if action == "send" else action, payload)
        return await call_owner(
            "operator-scoped",
            {"action": action, "agent": str(agent), "generation": generation, "values": payload},
        )

    @router.get("")
    async def roster() -> Response:
        return await call_owner("roster", {})

    @router.get("/aliases/{alias}")
    async def resolve_alias(alias: LegacyAgentAlias) -> Response:
        return await call_owner("resolve-alias", {"alias": alias})

    @router.get("/{agent}/timeline")
    async def timeline(
        agent: UUID7,
        after_id: int | None = None,
        limit: int | None = None,
        before_id: int | None = None,
        order: Literal["asc", "desc"] | None = None,
        generation: RequestedGeneration = None,
    ) -> Response:
        payload: dict[str, object] = {}
        if after_id is not None:
            payload["after_id"] = after_id
        if before_id is not None:
            payload["before_id"] = before_id
        if order is not None:
            payload["order"] = order
        if limit is not None:
            payload["limit"] = limit
        if generation is not None:
            payload["scope_generation"] = generation
        return await invoke("timeline", agent, generation, payload)

    @router.get("/{agent}/stream")
    async def live_stream(
        request: Request,
        agent: UUID7,
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
    ) -> Response:
        return await stream_live_chat(request, call_owner, agent, generation)

    @router.get("/{agent}/history")
    async def history(
        agent: UUID7,
        after_id: str | None = None,
        limit: int | None = None,
    ) -> Response:
        payload: dict[str, object] = {"agent": str(agent)}
        if after_id is not None:
            payload["after_id"] = after_id
        if limit is not None:
            payload["limit"] = limit
        return await call_owner("history", payload)

    @router.post("/{agent}/turns/{inbox_id}/cancel")
    async def cancel(
        agent: UUID7,
        inbox_id: ConfirmedSeq,
        submission: CancelSubmission,
        generation: RequestedGeneration = None,
    ) -> Response:
        if generation is not None and generation != submission.generation:
            raise HTTPException(409, "Operator cancellation scope changed")
        return await invoke(
            "cancel", agent, generation, {"inbox_id": inbox_id, "generation": submission.generation}
        )

    @router.post("/{agent}/inbox", name="agent_inbox")
    async def inbox(
        agent: UUID7, submission: InboxSubmission, generation: RequestedGeneration = None
    ) -> Response:
        return await invoke("send", agent, generation, submission.model_dump())

    return router


async def _invalid_request(request: Request, error: Exception) -> Response:
    if not isinstance(error, RequestValidationError):
        raise error
    route = request.scope.get("route")
    if isinstance(route, APIRoute) and route.name == "agent_inbox":
        return JSONResponse(
            {"detail": "The Node rejected this message before admission."},
            status_code=422,
            headers={
                "Cache-Control": "no-store",
                "X-Meiva-Inbox-Disposition": "rejected-before-admission",
            },
        )
    return await request_validation_exception_handler(request, error)


def create_app(
    owner_url: str,
    *,
    gateway_token: str,
    owner_token: str,
    frozen_chat: FrozenChatStore | None = None,
    frozen_chat_relay: FrozenChatRelay | None = None,
    frozen_context: FrozenContextStore | None = None,
    frozen_context_relay: FrozenContextRelay | None = None,
    status_peer: NodeStatusPeer | None = None,
    status_owner_home: Path | None = None,
    frozen_usage: FrozenUsageStore | None = None,
    live_chat_labels: LiveChatLabels | None = None,
) -> FastAPI:
    if frozen_context is not None and (
        frozen_context.chat is not frozen_chat or frozen_context_relay is None
    ):
        raise ValueError("Frozen context needs its original Chat store and local owner")
    if frozen_usage is not None and frozen_usage.chat is not frozen_chat:
        raise ValueError("Frozen usage requires its original trusted Chat store")
    if gateway_token == owner_token or not (gateway_token and owner_token):
        raise ValueError("The Node gateway and owner must use distinct, nonempty tokens")
    if status_owner_home is not None and not status_owner_home.is_absolute():
        raise ValueError("The expected status owner home must be an absolute path")

    digest = hashlib.sha256(gateway_token.encode("ascii")).hexdigest()
    owner = httpx.AsyncClient(
        base_url=_owner_origin(owner_url), headers=bearer_header(owner_token), trust_env=False
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        async with owner:
            yield

    def authenticate(authorization: Annotated[str | None, Header()] = None) -> None:
        if not verify_bearer_digest(authorization, (digest,)):
            raise HTTPException(
                401, "Node gateway authentication required", headers={"WWW-Authenticate": "Bearer"}
            )

    async def call_owner(path: str, payload: dict[str, object]) -> Response:
        try:
            reply = await owner.post(path, json=payload)
        except httpx.RequestError as exc:
            raise HTTPException(503, "Local agent owner is unavailable") from exc
        content_types = reply.headers.get_list("content-type")
        if (
            len(content_types) != 1
            or content_types[0].partition(";")[0] != "application/json"
            or reply.status_code in {401, 403}
            or reply.is_redirect
            or reply.is_server_error
        ):
            raise HTTPException(503, "Local agent owner is unavailable")
        return Response(
            reply.content,
            status_code=reply.status_code,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(_agent_routes(authenticate, call_owner))

    @app.get("/api/node/chat/live/agents", dependencies=[Depends(authenticate)])
    async def operator_live_agents() -> Response:
        response = await call_owner("operator-live-agents", {})
        if live_chat_labels is None or response.status_code != 200:
            return response
        try:
            labeled = live_chat_labels.apply(bytes(response.body))
        except ValueError:
            raise HTTPException(503, "Local agent owner roster is unavailable") from None
        return Response(
            labeled, media_type="application/json", headers={"Cache-Control": "no-store"}
        )

    app.add_exception_handler(RequestValidationError, _invalid_request)

    if frozen_chat is not None:
        app.include_router(frozen_chat_router(frozen_chat, authenticate, frozen_chat_relay))
        app.include_router(
            frozen_context_router(frozen_chat, frozen_context, authenticate, frozen_context_relay)
        )
        app.include_router(
            node_status_router(
                frozen_chat,
                authenticate,
                status_peer,
                owner,
                status_owner_home,
                clock=lambda: datetime.now(UTC),
            )
        )
    if frozen_usage is not None:
        app.include_router(frozen_usage_router(frozen_usage, authenticate))
    return app


class _Arguments(FrozenChatArguments, FrozenContextArguments, FrozenUsageArguments):
    home: Path
    owner_url: str
    token_file: Path
    owner_token_file: Path
    host: str
    port: int
    tls_cert_file: Path | None
    tls_key_file: Path | None
    frozen_chat_relay_profile: Path | None
    status_owner_home: Path | None
    live_chat_labels_file: Path | None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Serve a loopback owner through Node gateway routes"
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--owner-url", required=True)
    _ = parser.add_argument("--token-file", type=Path, required=True)
    _ = parser.add_argument("--owner-token-file", type=Path, required=True)
    _ = parser.add_argument("--host", default="127.0.0.1")
    _ = parser.add_argument("--port", type=int, default=8080)
    _ = parser.add_argument("--tls-cert-file", type=Path)
    _ = parser.add_argument("--tls-key-file", type=Path)
    frozen_chat_arguments(parser)
    frozen_context_arguments(parser)
    frozen_usage_arguments(parser)
    _ = parser.add_argument("--frozen-chat-relay-profile", type=Path)
    _ = parser.add_argument("--status-owner-home", type=Path)
    _ = parser.add_argument("--live-chat-labels-file", type=Path)
    args = parser.parse_args(namespace=_Arguments())

    try:
        tls = args.tls_cert_file is not None and args.tls_key_file is not None
        if (args.tls_cert_file is None) != (args.tls_key_file is None):
            raise ValueError("Both TLS files are required when configuring TLS")  # noqa: TRY301
        if not ip_address(args.host).is_loopback and not tls:
            raise ValueError("A non-loopback gateway bind requires TLS")  # noqa: TRY301
        home = args.home.resolve(strict=True)
        frozen_chat = load_frozen_chat(args, euid=os.geteuid())
        context = load_frozen_context(args, frozen_chat, clock=lambda: datetime.now(UTC))
        usage = load_frozen_usage(args, frozen_chat, clock=lambda: datetime.now(UTC))
        relay = None
        if args.frozen_chat_relay_profile is not None:
            if frozen_chat is None:
                raise ValueError("Frozen Chat relay requires approved frozen Chat evidence")  # noqa: TRY301
            relay = FrozenChatPeer.load(
                frozen_chat,
                home,
                args.frozen_chat_relay_profile,
                nonce=lambda: token_hex(32),
                context=context,
            )
        labels = (
            None
            if args.live_chat_labels_file is None
            else LiveChatLabels.load(home, args.live_chat_labels_file, euid=os.geteuid())
        )
        app = create_app(
            args.owner_url,
            gateway_token=_read_token(home, args.token_file),
            owner_token=_read_token(home, args.owner_token_file),
            frozen_chat=frozen_chat,
            frozen_chat_relay=relay,
            frozen_context=context,
            frozen_context_relay=relay,
            status_peer=relay,
            status_owner_home=args.status_owner_home,
            frozen_usage=usage,
            live_chat_labels=labels,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        ssl_certfile=args.tls_cert_file,
        ssl_keyfile=args.tls_key_file,
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
