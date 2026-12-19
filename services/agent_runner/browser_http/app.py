import asyncio
import re
import stat
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import UUID7, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from base.agents.history.live_cursor import MAX_TIMELINE_CURSOR_LENGTH
from base.agents.messages.quote import HostChatQuote
from base.agents.to_user.models import WorkspaceDocumentKind
from base.agents.upload_delivery.host_attachments import (
    AttachmentChunk,
    AttachmentId,
)
from base.api_contracts.ask import AnswerQuestions
from base.api_contracts.inbox_delivery import StrictInboxDelivery
from base.api_contracts.runtime_event import ConfirmedSeq
from base.api_contracts.web.attention import AttentionFocusIn
from base.api_contracts.web.routes import (
    AGENT_ACTIVITY,
    AGENT_ATTACHMENT,
    AGENT_ATTACHMENT_DISCARD,
    AGENT_ATTACHMENT_PARTS,
    AGENT_CANCEL,
    AGENT_COMMANDS,
    AGENT_FILES,
    AGENT_HISTORY,
    AGENT_INBOX,
    AGENT_LABEL,
    AGENT_QUESTION_ANSWERS,
    AGENT_QUESTIONS,
    AGENT_STEPS,
    AGENT_STREAM,
    AGENT_TIMELINE,
    AGENT_WORKSPACE_DOCUMENT,
    AGENTS,
    ATTENTION_FOCUS,
    CHAT_LIVE_AGENTS,
    COMMANDS,
    HEALTHZ,
)
from base.api_contracts.web.statistics import StatsWindowHours
from base.api_contracts.web.user_capability import HostLocalAction, UserAction
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

from .chat_view import node_chat_view_router
from .live_chat import stream_live_chat
from .notifications import node_notifications_router
from .schedules import node_schedules_router
from .session import NodeSessions
from .status import live_node_status_router
from .web_proxy import install_web_proxy

type CallHost = Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]]
# An agent by UUID or by its number: the host resolves the number (`interactions/user_routing/agent_ref.py`).
type AgentRef = UUID7 | LegacyAgentAlias
# The Agent being opened, by alias or UUID: listed even when it is a hidden worker.
type LiveRosterFocus = Annotated[
    str | None,
    Query(
        max_length=36, pattern=r"^(?:[1-9][0-9]{0,18}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$"
    ),
]
type _InvokeFn = Callable[[UserAction, AgentRef, dict[str, object]], Awaitable[Response]]
_FILE_VALUES = TypeAdapter(dict[str, JsonValue])


class InboxSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1)]
    content: str
    quote: HostChatQuote | None = None
    delivery: StrictInboxDelivery | None = None
    attachment_ids: Annotated[
        list[
            Annotated[
                str,
                Field(
                    pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
                ),
            ]
        ],
        Field(max_length=16),
    ] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_input(self) -> "InboxSubmission":
        if not self.content and not self.attachment_ids:
            raise ValueError("A Chat send requires text or attachments")
        return self


class QuestionSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1)]
    answers: AnswerQuestions


class LabelSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # The user's label for the Agent; the empty text clears it. The Agent's host validates it.
    label: str


def read_gateway_token(home: Path, file: Path) -> str:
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


async def _workspace_read(read: Awaitable[Response]) -> Response:
    try:
        response = await read
    except HTTPException as error:
        if error.status_code != 503:
            raise
        return JSONResponse({"code": "file_host_unreachable"}, status_code=503)
    if response.status_code == 400:
        values = _FILE_VALUES.validate_json(bytes(response.body))
        if values.get("code") == "file_outside_scope":
            response.status_code = 403
    return response


def _unwrap_commands_response(response: Response) -> Response:
    if response.status_code != 200:
        return response
    try:
        parsed = _FILE_VALUES.validate_json(bytes(response.body))
    except ValueError:
        return response
    commands = parsed.get("commands")
    if isinstance(commands, list):
        return JSONResponse(commands, headers={"Cache-Control": "no-store"})
    return response


def _register_question_and_display_routes(router: APIRouter, invoke: _InvokeFn) -> None:
    @router.get(AGENT_QUESTIONS)
    async def questions(agent: AgentRef) -> Response:
        return await invoke("questions", agent, {})

    @router.get(AGENT_STEPS)
    async def steps(agent: AgentRef) -> Response:
        return await invoke("steps", agent, {})

    @router.get(AGENT_COMMANDS)
    async def commands(agent: AgentRef) -> Response:
        return _unwrap_commands_response(await invoke("commands", agent, {}))

    @router.post(AGENT_QUESTION_ANSWERS)
    async def answer_questions(agent: AgentRef, submission: QuestionSubmission) -> Response:
        return await invoke("answer_questions", agent, submission.model_dump(mode="json"))


def _agent_routes(
    sessions: NodeSessions, call_host: CallHost, updating: asyncio.Event
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(sessions.authenticate)])

    # meiva:note
    # Every per-Agent call is a user call scoped to the Agent's host: the host that serves
    # this gateway authorizes it there, or relays it to the host that does.
    async def invoke(action: UserAction, agent: AgentRef, values: dict[str, object]) -> Response:
        payload = {**values, "agent": str(agent)}
        return await call_host(
            "user-scoped", {"action": action, "agent": str(agent), "values": payload}
        )

    @router.get(AGENTS)
    async def roster() -> Response:
        return await call_host("roster", {})

    @router.get(AGENT_TIMELINE)
    async def timeline(
        agent: AgentRef,
        after: Annotated[str | None, Query(max_length=MAX_TIMELINE_CURSOR_LENGTH)] = None,
        limit: int | None = None,
        before: Annotated[str | None, Query(max_length=MAX_TIMELINE_CURSOR_LENGTH)] = None,
        order: Literal["asc", "desc"] | None = None,
        before_prior_id: Annotated[str | None, Query(max_length=256)] = None,
    ) -> Response:
        payload: dict[str, object] = {}
        if after is not None:
            payload["after"] = after
        if before is not None:
            payload["before"] = before
        if order is not None:
            payload["order"] = order
        if limit is not None:
            payload["limit"] = limit
        if before_prior_id is not None:
            payload["before_prior_id"] = before_prior_id
        return await invoke("timeline", agent, payload)

    @router.get(AGENT_ACTIVITY)
    async def activity(
        agent: AgentRef,
        hours: Annotated[StatsWindowHours | None, Query()] = None,
    ) -> Response:
        return await invoke("activity", agent, {} if hours is None else {"hours": int(hours)})

    @router.get(AGENT_STREAM)
    async def live_stream(request: Request, agent: AgentRef) -> Response:
        return await stream_live_chat(request, call_host, agent, sessions.authorized, updating)

    @router.get(AGENT_WORKSPACE_DOCUMENT)
    async def workspace_document(
        agent: AgentRef,
        kind: WorkspaceDocumentKind,
    ) -> Response:
        reply = await invoke("workspace_document", agent, {"kind": kind})
        if reply.status_code == 404:
            raise HTTPException(
                403, "Workspace document read is not granted", headers={"Cache-Control": "no-store"}
            )
        return reply

    _register_question_and_display_routes(router, invoke)

    @router.get(AGENT_FILES)
    async def workspace_files(
        agent: AgentRef,
        mode: Literal["list", "content", "raw"],
        path: Annotated[str, Query(max_length=2048)] = "",
        offset: Annotated[int, Query(ge=0, le=50 << 20)] = 0,
        version: Annotated[str | None, Query(pattern=r"^[0-9a-f]{64}$")] = None,
        source_item_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
        via: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=2048)]] | None, Query(max_length=8)
        ] = None,
    ) -> Response:
        if mode == "list" and source_item_id is not None:
            return JSONResponse({"code": "file_outside_scope"}, status_code=403)
        return await _workspace_read(
            invoke(
                "workspace_files",
                agent,
                {
                    "mode": mode,
                    "path": path,
                    "offset": offset,
                    "version": version,
                    **({"source_item_id": source_item_id} if source_item_id is not None else {}),
                    **({"via": via} if via else {}),
                },
            )
        )

    @router.post(AGENT_ATTACHMENT_PARTS)
    async def stage_attachment(
        agent: AgentRef,
        attachment: AttachmentId,
        chunk: AttachmentChunk,
    ) -> Response:
        return await invoke(
            "attachment",
            agent,
            {
                **chunk.model_dump(mode="json"),
                "id": str(attachment),
                "mode": "stage",
            },
        )

    @router.get(AGENT_ATTACHMENT)
    async def read_attachment(
        agent: AgentRef,
        attachment: AttachmentId,
        offset: Annotated[int, Query(ge=0, le=50 << 20)] = 0,
    ) -> Response:
        return await invoke(
            "attachment",
            agent,
            {"id": str(attachment), "mode": "read", "offset": offset},
        )

    @router.post(AGENT_ATTACHMENT_DISCARD)
    async def discard_attachment(agent: AgentRef, attachment: AttachmentId) -> Response:
        return await invoke("attachment", agent, {"id": str(attachment), "mode": "discard"})

    @router.get(AGENT_HISTORY)
    async def history(
        agent: AgentRef,
        after_id: str | None = None,
        limit: int | None = None,
    ) -> Response:
        payload: dict[str, object] = {"agent": str(agent)}
        if after_id is not None:
            payload["after_id"] = after_id
        if limit is not None:
            payload["limit"] = limit
        return await call_host("history", payload)

    @router.post(AGENT_CANCEL)
    async def cancel(agent: AgentRef, inbox_id: ConfirmedSeq) -> Response:
        return await invoke("cancel", agent, {"inbox_id": inbox_id})

    @router.post(AGENT_LABEL)
    async def label(agent: AgentRef, submission: LabelSubmission) -> Response:
        return await invoke("label", agent, submission.model_dump(mode="json"))

    @router.post(AGENT_INBOX, name="agent_inbox")
    async def inbox(agent: AgentRef, submission: InboxSubmission) -> Response:
        if submission.attachment_ids:
            return await invoke(
                "attachment",
                agent,
                {
                    **submission.model_dump(mode="json", exclude_none=True),
                    "mode": "send",
                },
            )
        return await invoke(
            "send",
            agent,
            submission.model_dump(mode="json", exclude={"attachment_ids"}, exclude_none=True),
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


def _with_release_header(app: ASGIApp, release: str) -> ASGIApp:
    # Wrap the entire app so even FastAPI's outer error handler gets the serving release.
    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        async def send_release(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Meiva-Release"] = release
            await send(message)

        if scope["type"] == "http" and Request(scope).url.path.startswith("/api/"):
            await app(scope, receive, send_release)
        else:
            await app(scope, receive, send)

    return serve


def create_browser_app(
    call_host: CallHost,
    *,
    gateway_token_digest: str,
    monotonic: Callable[[], float],
    wall_clock: Callable[[], float],
    mint_session: Callable[[], str],
    browser_origins: tuple[str, ...] = (),
    session_db_path: Path | None = None,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
    extra_routers: tuple[APIRouter, ...] = (),
    commit_sha: str | None = None,
    web_upstream_port: int | None = None,
    updating: asyncio.Event | None = None,
) -> ASGIApp:
    app = build_browser_fastapi_app(
        call_host,
        gateway_token_digest=gateway_token_digest,
        monotonic=monotonic,
        wall_clock=wall_clock,
        mint_session=mint_session,
        browser_origins=browser_origins,
        session_db_path=session_db_path,
        lifespan=lifespan,
        extra_routers=extra_routers,
        commit_sha=commit_sha,
        web_upstream_port=web_upstream_port,
        updating=updating,
    )
    return _with_release_header(app, f"rel-{commit_sha}" if commit_sha is not None else "unknown")


def build_browser_fastapi_app(
    call_host: CallHost,
    *,
    gateway_token_digest: str,
    monotonic: Callable[[], float],
    wall_clock: Callable[[], float],
    mint_session: Callable[[], str],
    browser_origins: tuple[str, ...] = (),
    session_db_path: Path | None = None,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
    extra_routers: tuple[APIRouter, ...] = (),
    commit_sha: str | None = None,
    web_upstream_port: int | None = None,
    updating: asyncio.Event | None = None,
) -> FastAPI:
    sessions = NodeSessions(
        gateway_token_digest,
        browser_origins,
        monotonic,
        mint_session,
        session_db_path=session_db_path,
        wall_clock=wall_clock,
    )
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(sessions.router())
    app.include_router(
        _agent_routes(sessions, call_host, updating if updating is not None else asyncio.Event())
    )
    app.include_router(node_chat_view_router(sessions, call_host))
    app.include_router(node_notifications_router(sessions.authenticate, call_host))
    app.include_router(live_node_status_router(sessions.authenticate, call_host))
    app.include_router(node_schedules_router(sessions.authenticate, call_host))
    for extra in extra_routers:
        app.include_router(extra)

    @app.get(COMMANDS, dependencies=[Depends(sessions.authenticate)])
    async def host_commands() -> Response:
        return _unwrap_commands_response(await call_host("commands", {}))

    @app.get(CHAT_LIVE_AGENTS, dependencies=[Depends(sessions.authenticate)])
    async def user_live_agents(focus: LiveRosterFocus = None) -> Response:
        return await call_host("user-live-agents", {} if focus is None else {"focus": focus})

    @app.post(ATTENTION_FOCUS, dependencies=[Depends(sessions.authenticate)])
    async def attention_focus(submission: AttentionFocusIn) -> Response:
        reply = await call_host("attention-focus", submission.model_dump(mode="json"))
        if reply.status_code not in {200, 202}:
            raise HTTPException(
                503,
                "Local Agent Host attention tracking is unavailable",
                headers={"Cache-Control": "no-store"},
            )
        return Response(
            reply.body,
            status_code=202,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    @app.get(HEALTHZ)
    async def healthz() -> dict[str, object]:
        if commit_sha is not None:
            return {"ok": True, "sha": commit_sha}
        return {"ok": True}

    app.add_exception_handler(RequestValidationError, _invalid_request)
    if web_upstream_port is not None:
        install_web_proxy(app, web_upstream_port)
    return app
