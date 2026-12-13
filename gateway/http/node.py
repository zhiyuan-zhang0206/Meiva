import argparse
import hashlib
import os
import random
import re
import stat
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import UUID7, BaseModel, ConfigDict, Field

from base.agents.messages.quote import OwnerChatQuote
from base.agents.to_user.models import WorkspaceDocumentKind
from base.api_contracts.ask import AnswerQuestions
from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq
from base.clock import SYSTEM_TIMERS
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias
from base.host.net.auth import bearer_header, new_session_id
from gateway.http.live_chat import stream_live_chat
from gateway.http.live_labels import LiveChatLabels
from gateway.http.node_chat_view import node_chat_view_router
from gateway.http.node_session import NodeSessions
from gateway.http.node_status import live_node_status_router


class InboxSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1)]
    content: Annotated[str, Field(min_length=1)]
    quote: OwnerChatQuote | None = None


class QuestionSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1)]
    answers: AnswerQuestions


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


def _agent_routes(sessions: NodeSessions, call_owner: CallOwner) -> APIRouter:
    router = APIRouter(prefix="/api/node/agents", dependencies=[Depends(sessions.authenticate)])

    async def invoke(
        action: Literal[
            "send", "cancel", "timeline", "workspace_document", "questions", "answer_questions"
        ],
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
        before_prior_id: Annotated[str | None, Query(max_length=256)] = None,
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
        if before_prior_id is not None:
            payload["before_prior_id"] = before_prior_id
        if generation is not None:
            payload["scope_generation"] = generation
        return await invoke("timeline", agent, generation, payload)

    @router.get("/{agent}/stream")
    async def live_stream(
        request: Request,
        agent: UUID7,
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
    ) -> Response:
        return await stream_live_chat(request, call_owner, agent, generation, sessions.authorized)

    @router.get("/{agent}/workspace/{kind}")
    async def workspace_document(
        request: Request,
        agent: UUID7,
        kind: WorkspaceDocumentKind,
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
    ) -> Response:
        if request.query_params.multi_items() != [("generation", str(generation))]:
            raise HTTPException(400, "Workspace document takes only a placement generation")
        reply = await invoke("workspace_document", agent, generation, {"kind": kind})
        if reply.status_code == 404:
            raise HTTPException(
                403, "Workspace document read is not granted", headers={"Cache-Control": "no-store"}
            )
        return reply

    @router.get("/{agent}/questions")
    async def questions(
        agent: UUID7, generation: Annotated[int, Query(ge=0, le=MAX_SEQ)]
    ) -> Response:
        return await invoke("questions", agent, generation, {})

    @router.post("/{agent}/questions/answers")
    async def answer_questions(
        agent: UUID7,
        submission: QuestionSubmission,
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
    ) -> Response:
        return await invoke(
            "answer_questions", agent, generation, submission.model_dump(mode="json")
        )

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
        return await invoke(
            "send", agent, generation, submission.model_dump(mode="json", exclude_none=True)
        )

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
    live_chat_labels: LiveChatLabels | None = None,
    browser_origins: tuple[str, ...] = (),
) -> FastAPI:
    if gateway_token == owner_token or not (gateway_token and owner_token):
        raise ValueError("The Node gateway and owner must use distinct, nonempty tokens")

    digest = hashlib.sha256(gateway_token.encode("ascii")).hexdigest()
    owner = httpx.AsyncClient(
        base_url=_owner_origin(owner_url), headers=bearer_header(owner_token), trust_env=False
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        async with owner:
            yield

    sessions = NodeSessions(
        digest,
        browser_origins,
        SYSTEM_TIMERS.monotonic,
        lambda: new_session_id(random.SystemRandom()),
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
    app.include_router(sessions.router())
    app.include_router(_agent_routes(sessions, call_owner))
    app.include_router(node_chat_view_router(sessions, call_owner))
    app.include_router(live_node_status_router(sessions.authenticate, call_owner))

    @app.get("/api/node/chat/live/agents", dependencies=[Depends(sessions.authenticate)])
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

    return app


class _Arguments(argparse.Namespace):
    home: Path
    owner_url: str
    token_file: Path
    owner_token_file: Path
    host: str
    port: int
    tls_cert_file: Path | None
    tls_key_file: Path | None
    live_chat_labels_file: Path | None
    browser_origin: list[str]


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
    _ = parser.add_argument("--live-chat-labels-file", type=Path)
    _ = parser.add_argument("--browser-origin", action="append", default=[])
    args = parser.parse_args(namespace=_Arguments())

    try:
        tls = args.tls_cert_file is not None and args.tls_key_file is not None
        if (args.tls_cert_file is None) != (args.tls_key_file is None):
            raise ValueError("Both TLS files are required when configuring TLS")  # noqa: TRY301
        if not ip_address(args.host).is_loopback and not tls:
            raise ValueError("A non-loopback gateway bind requires TLS")  # noqa: TRY301
        home = args.home.resolve(strict=True)
        labels = (
            None
            if args.live_chat_labels_file is None
            else LiveChatLabels.load(home, args.live_chat_labels_file, euid=os.geteuid())
        )
        app = create_app(
            args.owner_url,
            gateway_token=_read_token(home, args.token_file),
            owner_token=_read_token(home, args.owner_token_file),
            live_chat_labels=labels,
            browser_origins=tuple(args.browser_origin),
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
