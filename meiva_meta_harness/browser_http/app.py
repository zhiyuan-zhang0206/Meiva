import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import UUID7, Field
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from base.agents.to_user.models import WorkspaceDocumentKind
from base.api_contracts.conversation.live_chat import LiveTurnID
from base.api_contracts.conversation.timeline_v4 import MAX_TIMELINE_PAGE_LIMIT
from base.api_contracts.harness.values import AttachmentId
from base.api_contracts.host.create_agent import CreateAgentSubmission
from base.api_contracts.runtime_event import AgentAlias
from base.api_contracts.web.statistics import StatsWindowHours
from base.api_contracts.web.submissions import (
    ForkSubmission,
    LabelSubmission,
    NestSubmission,
    QuestionSubmission,
)
from meiva_meta_harness.browser_http.contracts.attention import AttentionFocusIn
from meiva_meta_harness.browser_http.contracts.routes import (
    AGENT_ACTIVITY,
    AGENT_ATTACHMENT,
    AGENT_ATTACHMENT_DISCARD,
    AGENT_ATTACHMENT_PARTS,
    AGENT_CANCEL,
    AGENT_COMMANDS,
    AGENT_CREATE_OPTIONS,
    AGENT_FILE_MEDIA,
    AGENT_FILES,
    AGENT_FORK,
    AGENT_INBOX,
    AGENT_LABEL,
    AGENT_NEST,
    AGENT_QUESTION_ANSWERS,
    AGENT_QUESTIONS,
    AGENT_STEPS,
    AGENT_STREAM,
    AGENT_TIMELINE,
    AGENT_WORKSPACE_DOCUMENT,
    AGENTS,
    API,
    ATTENTION_FOCUS,
    CHAT_LIVE_AGENTS_STREAM,
    COMMANDS,
    HEALTHZ,
)
from meiva_meta_harness.browser_http.contracts.session import BrowserError
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction, UserAction
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery
from meiva_meta_harness.domain.upload_delivery.browser_submission import InboxSubmission
from meiva_meta_harness.domain.upload_delivery.host_attachments import AttachmentChunk
from meiva_meta_harness.host.net.browser_origins import Door

from .chat_view import node_chat_view_router
from .doors import Admit, Doors
from .file_media import OpenFileStream, stream_file
from .file_preview import preview_router
from .fleet_activity import node_fleet_activity_router
from .live_chat import (
    OpenConversationStream,
    OpenRosterStream,
    stream_live_chat,
    stream_roster,
)
from .notifications import node_notifications_router
from .schedules import node_schedules_router
from .session import NodeSessions
from .status import live_node_status_router

type CallHost = Callable[[HostLocalAction, dict[str, object]], Awaitable[Response]]
# An agent by UUID or by its alias: the host resolves the alias (`interactions/user_routing/agent_ref.py`).
type AgentRef = UUID7 | AgentAlias
# The Agent being opened, by alias or UUID: listed even when it is a hidden worker.
type LiveRosterFocus = Annotated[
    str | None,
    Query(
        max_length=36, pattern=r"^(?:[1-9][0-9]{0,18}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$"
    ),
]


@dataclass(frozen=True, slots=True)
class AgentTarget:
    agent: AgentRef
    host: str | None
    """The Host the page's Agent list has the Agent on."""


def _agent_target(
    agent: AgentRef, host: Annotated[str | None, Query(max_length=128)] = None
) -> AgentTarget:
    return AgentTarget(agent, host)


type TargetRef = Annotated[AgentTarget, Depends(_agent_target)]
type _InvokeFn = Callable[[UserAction, AgentTarget, dict[str, object]], Awaitable[Response]]


_log = logging.getLogger(__name__)

# The browser may drop a message with this answer: no Host has taken it.
_REJECTED_BEFORE_ADMISSION = {"X-Meiva-Inbox-Disposition": "rejected-before-admission"}


def _register_question_and_display_routes(router: APIRouter, invoke: _InvokeFn) -> None:
    @router.get(AGENT_QUESTIONS)
    async def questions(agent: TargetRef) -> Response:
        return await invoke("questions", agent, {})

    @router.get(AGENT_STEPS)
    async def steps(agent: TargetRef) -> Response:
        return await invoke("steps", agent, {})

    @router.get(AGENT_COMMANDS)
    async def commands(agent: TargetRef) -> Response:
        return await invoke("commands", agent, {})

    @router.post(AGENT_QUESTION_ANSWERS)
    async def answer_questions(agent: TargetRef, submission: QuestionSubmission) -> Response:
        return await invoke("answer_questions", agent, submission.model_dump(mode="json"))


def _file_media_router(
    authenticate: Callable[[Request], None],
    open_file: OpenFileStream | None,
    updating: asyncio.Event,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.get(AGENT_FILE_MEDIA)
    async def file_media(
        request: Request,
        agent: AgentRef,
        path: Annotated[str, Query(min_length=1, max_length=2048)],
        source_item_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
        via: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=2048)]] | None, Query(max_length=8)
        ] = None,
        *,
        download: bool = False,
    ) -> Response:
        query = FileMediaQuery(
            path=path,
            source_item_id=source_item_id,
            via=via or [],
            download=download,
        )
        return await stream_file(request, open_file, agent, query, updating)

    return router


def _agent_routes(
    sessions: NodeSessions,
    call_host: CallHost,
    updating: asyncio.Event,
    open_conversation: OpenConversationStream | None,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(sessions.authenticate)])

    # meiva:note
    # Every per-Agent call is a user call scoped to the Agent's host: the host that serves
    # this gateway authorizes it there, or relays it to the host that does.
    async def invoke(
        action: UserAction, target: AgentTarget, values: dict[str, object]
    ) -> Response:
        agent = str(target.agent)
        call: dict[str, object] = {
            "action": action,
            "agent": agent,
            "values": {**values, "agent": agent},
        }
        if target.host is not None:
            call["host"] = target.host
        return await call_host("user-scoped", call)

    @router.get(AGENTS)
    async def roster() -> Response:
        reply = await call_host("roster", {})
        reply.headers["Cache-Control"] = "no-store"
        return reply

    @router.get(AGENT_CREATE_OPTIONS)
    async def create_agent_options() -> Response:
        reply = await call_host("create-agent-options", {})
        reply.headers["Cache-Control"] = "no-store"
        return reply

    @router.post(AGENTS)
    async def create_agent(submission: CreateAgentSubmission) -> Response:
        reply = await call_host("create-agent", submission.model_dump(mode="json"))
        reply.headers["Cache-Control"] = "no-store"
        return reply

    @router.get(AGENT_TIMELINE)
    async def timeline(
        agent: TargetRef,
        before_seq: Annotated[str | None, Query(pattern=r"^[1-9][0-9]*$")] = None,
        after_seq: Annotated[str | None, Query(pattern=r"^(?:0|[1-9][0-9]*)$")] = None,
        limit: Annotated[int | None, Query(ge=1, le=MAX_TIMELINE_PAGE_LIMIT)] = None,
    ) -> Response:
        if before_seq is not None and after_seq is not None:
            raise HTTPException(400, "before_seq and after_seq are mutually exclusive")
        payload: dict[str, object] = {}
        if before_seq is not None:
            payload["before_seq"] = before_seq
        if after_seq is not None:
            payload["after_seq"] = after_seq
        if limit is not None:
            payload["limit"] = limit
        return await invoke("timeline", agent, payload)

    @router.get(AGENT_ACTIVITY)
    async def activity(
        agent: TargetRef,
        hours: Annotated[StatsWindowHours | None, Query()] = None,
    ) -> Response:
        return await invoke("activity", agent, {} if hours is None else {"hours": int(hours)})

    @router.get(AGENT_STREAM)
    async def live_stream(request: Request, agent: AgentRef) -> Response:
        return await stream_live_chat(
            request, open_conversation, agent, sessions.authorized, updating
        )

    @router.get(AGENT_WORKSPACE_DOCUMENT)
    async def workspace_document(
        agent: TargetRef,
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
        agent: TargetRef,
        mode: str,
        path: Annotated[str, Query(max_length=2048)] = "",
        source_item_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
        via: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=2048)]] | None, Query(max_length=8)
        ] = None,
    ) -> Response:
        if mode not in {"list", "content"}:
            raise HTTPException(404, "Unknown file route")
        return await invoke(
            "workspace_files",
            agent,
            {
                "mode": mode,
                "path": path,
                **({"source_item_id": source_item_id} if source_item_id is not None else {}),
                **({"via": via} if via else {}),
            },
        )

    @router.post(AGENT_ATTACHMENT_PARTS)
    async def stage_attachment(
        agent: TargetRef,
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
        agent: TargetRef,
        attachment: AttachmentId,
        offset: Annotated[int, Query(ge=0, le=50 << 20)] = 0,
    ) -> Response:
        return await invoke(
            "attachment",
            agent,
            {"id": str(attachment), "mode": "read", "offset": offset},
        )

    @router.post(AGENT_ATTACHMENT_DISCARD)
    async def discard_attachment(agent: TargetRef, attachment: AttachmentId) -> Response:
        return await invoke("attachment", agent, {"id": str(attachment), "mode": "discard"})

    @router.post(AGENT_CANCEL)
    async def cancel(agent: TargetRef, turn_id: LiveTurnID) -> Response:
        return await invoke("cancel", agent, {"turn_id": turn_id})

    @router.post(AGENT_LABEL)
    async def label(agent: TargetRef, submission: LabelSubmission) -> Response:
        return await invoke("label", agent, submission.model_dump(mode="json"))

    @router.post(AGENT_NEST)
    async def nest(agent: TargetRef, submission: NestSubmission) -> Response:
        return await invoke("nest", agent, submission.model_dump(mode="json"))

    @router.post(AGENT_FORK)
    async def fork(agent: TargetRef, submission: ForkSubmission) -> Response:
        reply = await invoke("fork", agent, submission.model_dump(mode="json"))
        reply.headers["Cache-Control"] = "no-store"
        return reply

    @router.post(AGENT_INBOX, name="agent_inbox")
    async def inbox(agent: TargetRef, submission: InboxSubmission) -> Response:
        if submission.attachment_ids:
            return await invoke(
                "attachment",
                agent,
                {
                    **submission.model_dump(mode="json", exclude_none=True),
                    "mode": "send",
                },
            )
        reply = await invoke(
            "send",
            agent,
            submission.model_dump(mode="json", exclude={"attachment_ids"}, exclude_none=True),
        )
        if reply.status_code == 422:
            reply.headers.update(_REJECTED_BEFORE_ADMISSION)
        return reply

    return router


async def _invalid_request(request: Request, error: Exception) -> Response:
    if not isinstance(error, RequestValidationError):
        raise error
    route = request.scope.get("route")
    if isinstance(route, APIRoute) and route.name == "agent_inbox":
        # None of the request: a validation error can repeat what the user sent.
        _log.warning(
            "User call refused: action=send agent=%s status=422 stage=admission",
            request.path_params.get("agent"),
        )
        return JSONResponse(
            BrowserError(error="The Node rejected this message before admission.").wire(),
            status_code=422,
            headers={"Cache-Control": "no-store", **_REJECTED_BEFORE_ADMISSION},
        )
    if request.url.path.startswith(API + "/"):
        return JSONResponse(BrowserError(error="Invalid request payload").wire(), status_code=422)
    return await request_validation_exception_handler(request, error)


async def _browser_http_error(request: Request, error: Exception) -> Response:
    if not isinstance(error, StarletteHTTPException):
        raise error
    if not request.url.path.startswith(API + "/"):
        return await http_exception_handler(request, error)
    return JSONResponse(
        BrowserError(error=str(error.detail)).wire(),
        status_code=error.status_code,
        headers=error.headers,
    )


def _host_routes(
    authenticate: Callable[[Request], None],
    authorized: Callable[[Request], bool],
    call_host: CallHost,
    updating: asyncio.Event,
    open_roster: OpenRosterStream | None,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.get(COMMANDS)
    async def host_commands() -> Response:
        return await call_host("commands", {})

    @router.get(CHAT_LIVE_AGENTS_STREAM)
    async def live_agents_stream(request: Request, focus: LiveRosterFocus = None) -> Response:
        return await stream_roster(request, open_roster, focus, authorized, updating)

    @router.post(ATTENTION_FOCUS)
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

    return router


def _health_router(commit_sha: str | None) -> APIRouter:
    router = APIRouter()

    @router.get(HEALTHZ)
    async def healthz() -> dict[str, object]:
        if commit_sha is not None:
            return {"ok": True, "sha": commit_sha}
        return {"ok": True}

    return router


def with_release_header(app: ASGIApp, release: str) -> ASGIApp:
    # Wrap the entire app so even FastAPI's outer error handler gets the serving release.
    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        async def send_release(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Meiva-Release"] = release
            await send(message)

        if scope["type"] == "http" and Request(scope).url.path.startswith(API + "/"):
            await app(scope, receive, send_release)
        else:
            await app(scope, receive, send)

    return serve


def build_browser_fastapi_app(
    call_host: CallHost,
    *,
    gateway_token_digest: str,
    monotonic: Callable[[], float],
    wall_clock: Callable[[], float],
    mint_session: Callable[[], str],
    admit: Admit,
    browser_origins: tuple[str, ...] = (),
    session_db_path: Path,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
    extra_routers: tuple[APIRouter, ...] = (),
    mcp_router: APIRouter | None = None,
    commit_sha: str | None = None,
    updating: asyncio.Event | None = None,
    open_conversation: OpenConversationStream | None = None,
    open_roster: OpenRosterStream | None = None,
    open_file: OpenFileStream | None = None,
) -> FastAPI:
    """The Host's HTTP app. `admit` says who a request is from; `extra_routers` are local only."""
    sessions = NodeSessions(
        gateway_token_digest,
        browser_origins,
        monotonic,
        mint_session,
        session_db_path=session_db_path,
        wall_clock=wall_clock,
    )
    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    doors = Doors(app, admit)
    web = Door.PUBLIC_WEB
    doors.mount(sessions.router(), web)
    updating = updating if updating is not None else asyncio.Event()
    # Before the Agent routes: `files/media` would otherwise match `files/{mode}`.
    doors.mount(
        preview_router(sessions.authenticate, open_file, updating, monotonic, mint_session), web
    )
    doors.mount(_file_media_router(sessions.authenticate_media, open_file, updating), web)
    doors.mount(
        _agent_routes(
            sessions,
            call_host,
            updating,
            open_conversation,
        ),
        web,
    )
    doors.mount(node_chat_view_router(sessions, call_host), web)
    doors.mount(node_notifications_router(sessions.authenticate, call_host), web)
    doors.mount(live_node_status_router(sessions.authenticate, call_host), web)
    doors.mount(node_schedules_router(sessions.authenticate, call_host), web)
    doors.mount(node_fleet_activity_router(sessions.authenticate, call_host), web)
    doors.mount(
        _host_routes(sessions.authenticate, sessions.authorized, call_host, updating, open_roster),
        web,
    )
    for extra in extra_routers:
        doors.mount(extra)
    if mcp_router is not None:
        doors.mount(mcp_router, Door.CLOUD_MCP)

    doors.mount(_health_router(commit_sha))
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_exception_handler(StarletteHTTPException, _browser_http_error)
    return app
