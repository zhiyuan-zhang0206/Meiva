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

from base.agents.messages.quote import HostChatQuote
from base.agents.to_user.models import WorkspaceDocumentKind
from base.agents.upload_delivery.host_attachments import (
    AttachmentChunk,
    AttachmentId,
)
from base.api_contracts.ask import AnswerQuestions
from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq
from base.api_contracts.web.attention import AttentionFocusIn
from base.api_contracts.web.statistics import StatsWindowHours
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

from .chat_view import node_chat_view_router
from .live_chat import stream_live_chat
from .live_labels import LiveChatLabels
from .schedules import node_schedules_router
from .session import NodeSessions
from .status import live_node_status_router
from .web_proxy import install_web_proxy

type CallHost = Callable[[str, dict[str, object]], Awaitable[Response]]
type RequestedGeneration = Annotated[int | None, Query(ge=0, le=MAX_SEQ)]
# An agent by UUID or by its number: the host resolves the number (`interactions/operator_routing/agent_ref.py`).
type AgentRef = UUID7 | LegacyAgentAlias
# The Agent being opened, by alias or UUID: listed even when it is a hidden worker.
type LiveRosterFocus = Annotated[
    str | None,
    Query(
        max_length=36, pattern=r"^(?:[1-9][0-9]{0,18}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$"
    ),
]
type InvokeAction = Literal[
    "send",
    "cancel",
    "timeline",
    "activity",
    "workspace_document",
    "questions",
    "answer_questions",
    "steps",
    "workspace_files",
    "attachment",
    "commands",
]
type _InvokeFn = Callable[
    [InvokeAction, AgentRef, int | None, dict[str, object]], Awaitable[Response]
]
_FILE_VALUES = TypeAdapter(dict[str, JsonValue])


class InboxSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_key: Annotated[str, Field(min_length=1)]
    content: str
    quote: HostChatQuote | None = None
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


class CancelSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # An open Chat view's pin; an operator who names only the turn leaves it to the host.
    generation: Annotated[int, Field(ge=0, le=MAX_SEQ)] | None = None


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


def _cancel_values(
    inbox_id: ConfirmedSeq, submission: CancelSubmission, generation: int | None
) -> dict[str, object]:
    pinned = submission.generation
    if generation is not None and pinned is not None and generation != pinned:
        raise HTTPException(409, "Operator cancellation scope changed")
    values: dict[str, object] = {"inbox_id": inbox_id}
    return values if pinned is None else {**values, "generation": pinned}


def _register_question_and_display_routes(router: APIRouter, invoke: _InvokeFn) -> None:
    @router.get("/{agent}/questions")
    async def questions(agent: AgentRef, generation: RequestedGeneration = None) -> Response:
        return await invoke("questions", agent, generation, {})

    @router.get("/{agent}/steps")
    async def steps(agent: AgentRef, generation: RequestedGeneration = None) -> Response:
        return await invoke("steps", agent, generation, {})

    @router.get("/{agent}/commands")
    async def commands(agent: AgentRef, generation: RequestedGeneration = None) -> Response:
        return _unwrap_commands_response(await invoke("commands", agent, generation, {}))

    @router.post("/{agent}/questions/answers")
    @router.post("/{agent}/questions/answer")
    async def answer_questions(
        agent: AgentRef,
        submission: QuestionSubmission,
        generation: RequestedGeneration = None,
    ) -> Response:
        return await invoke(
            "answer_questions", agent, generation, submission.model_dump(mode="json")
        )


def _agent_routes(sessions: NodeSessions, call_host: CallHost) -> APIRouter:
    router = APIRouter(prefix="/api/agents", dependencies=[Depends(sessions.authenticate)])

    async def invoke(
        action: InvokeAction,
        agent: AgentRef,
        generation: int | None,
        values: dict[str, object],
    ) -> Response:
        payload = {**values, "agent": str(agent)}
        if generation is None:
            return await call_host("inbox" if action == "send" else action, payload)
        return await call_host(
            "operator-scoped",
            {"action": action, "agent": str(agent), "generation": generation, "values": payload},
        )

    @router.get("")
    async def roster() -> Response:
        return await call_host("roster", {})

    @router.get("/{agent}/timeline")
    async def timeline(
        agent: AgentRef,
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

    @router.get("/{agent}/activity")
    async def activity(
        agent: AgentRef,
        hours: Annotated[StatsWindowHours | None, Query()] = None,
        generation: RequestedGeneration = None,
    ) -> Response:
        return await invoke(
            "activity", agent, generation, {} if hours is None else {"hours": int(hours)}
        )

    @router.get("/{agent}/stream")
    async def live_stream(
        request: Request,
        agent: AgentRef,
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
    ) -> Response:
        return await stream_live_chat(request, call_host, agent, generation, sessions.authorized)

    @router.get("/{agent}/workspace/{kind}")
    async def workspace_document(
        request: Request,
        agent: AgentRef,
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

    _register_question_and_display_routes(router, invoke)

    @router.get("/{agent}/files/{mode}")
    async def workspace_files(
        agent: AgentRef,
        mode: Literal["list", "content", "raw"],
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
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
                generation,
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

    @router.post("/{agent}/attachments/{attachment}/parts")
    async def stage_attachment(
        agent: AgentRef,
        attachment: AttachmentId,
        chunk: AttachmentChunk,
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
    ) -> Response:
        return await invoke(
            "attachment",
            agent,
            generation,
            {
                **chunk.model_dump(mode="json"),
                "id": str(attachment),
                "mode": "stage",
            },
        )

    @router.get("/{agent}/attachments/{attachment}")
    async def read_attachment(
        agent: AgentRef,
        attachment: AttachmentId,
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
        offset: Annotated[int, Query(ge=0, le=50 << 20)] = 0,
    ) -> Response:
        return await invoke(
            "attachment",
            agent,
            generation,
            {"id": str(attachment), "mode": "read", "offset": offset},
        )

    @router.post("/{agent}/attachments/{attachment}/discard")
    async def discard_attachment(
        agent: AgentRef,
        attachment: AttachmentId,
        generation: Annotated[int, Query(ge=0, le=MAX_SEQ)],
    ) -> Response:
        return await invoke(
            "attachment", agent, generation, {"id": str(attachment), "mode": "discard"}
        )

    @router.get("/{agent}/history")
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

    @router.post("/{agent}/turns/{inbox_id}/cancel")
    async def cancel(
        agent: AgentRef,
        inbox_id: ConfirmedSeq,
        submission: CancelSubmission,
        generation: RequestedGeneration = None,
    ) -> Response:
        return await invoke(
            "cancel", agent, generation, _cancel_values(inbox_id, submission, generation)
        )

    @router.post("/{agent}/inbox", name="agent_inbox")
    async def inbox(
        agent: AgentRef, submission: InboxSubmission, generation: RequestedGeneration = None
    ) -> Response:
        if submission.attachment_ids:
            if generation is None:
                raise HTTPException(422, "Chat attachments require a current placement generation")
            return await invoke(
                "attachment",
                agent,
                generation,
                {
                    **submission.model_dump(mode="json", exclude_none=True),
                    "mode": "send",
                },
            )
        return await invoke(
            "send",
            agent,
            generation,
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


def create_browser_app(
    call_host: CallHost,
    *,
    gateway_token_digest: str,
    monotonic: Callable[[], float],
    wall_clock: Callable[[], float],
    mint_session: Callable[[], str],
    live_chat_labels: LiveChatLabels | None = None,
    browser_origins: tuple[str, ...] = (),
    session_db_path: Path | None = None,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
    extra_routers: tuple[APIRouter, ...] = (),
    commit_sha: str | None = None,
    web_upstream_port: int | None = None,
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
    app.include_router(_agent_routes(sessions, call_host))
    app.include_router(node_chat_view_router(sessions, call_host))
    app.include_router(live_node_status_router(sessions.authenticate, call_host))
    app.include_router(node_schedules_router(sessions.authenticate, call_host))
    for extra in extra_routers:
        app.include_router(extra)

    @app.get("/api/commands", dependencies=[Depends(sessions.authenticate)])
    async def host_commands() -> Response:
        return _unwrap_commands_response(await call_host("commands", {}))

    @app.get("/api/chat/live/agents", dependencies=[Depends(sessions.authenticate)])
    async def operator_live_agents(focus: LiveRosterFocus = None) -> Response:
        response = await call_host(
            "operator-live-agents", {} if focus is None else {"focus": focus}
        )
        if live_chat_labels is None or response.status_code != 200:
            return response
        try:
            labeled = live_chat_labels.apply(bytes(response.body))
        except ValueError:
            raise HTTPException(503, "Local agent host roster is unavailable") from None
        return Response(
            labeled, media_type="application/json", headers={"Cache-Control": "no-store"}
        )

    @app.post("/api/attention/focus", dependencies=[Depends(sessions.authenticate)])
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

    @app.get("/healthz")
    async def healthz() -> dict[str, object]:
        if commit_sha is not None:
            return {"ok": True, "sha": commit_sha}
        return {"ok": True}

    app.add_exception_handler(RequestValidationError, _invalid_request)
    if web_upstream_port is not None:
        install_web_proxy(app, web_upstream_port)
    return app
