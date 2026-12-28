"""Single-origin ASGI proxy combining built Next.js (`ui/web`) and real `file_stream()`."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Generator, Iterable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from random import SystemRandom
from typing import Literal
from uuid import UUID

import httpx
import uvicorn
from fastapi import APIRouter, Depends, FastAPI
from pydantic import TypeAdapter
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from base.api_contracts.conversation.live_chat import ChatViewWrite
from base.api_contracts.conversation.open_question import OpenQuestionsFeed, QuestionsChanged
from base.api_contracts.host.create_agent import CreateAgentSubmission
from base.api_contracts.web.submissions import LabelSubmission, QuestionSubmission
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from base.host.net.auth import new_session_id
from meiva_meta_harness.browser_http.contracts import routes
from meiva_meta_harness.browser_http.contracts.receipts import CancelTurnReceipt
from meiva_meta_harness.browser_http.doors import Doors
from meiva_meta_harness.browser_http.file_preview import preview_router
from meiva_meta_harness.browser_http.session import NodeSessions
from meiva_meta_harness.domain.to_user.file_hold import FileHold
from meiva_meta_harness.domain.to_user.file_stream import FileStream, file_stream, fixed_stream
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy
from meiva_meta_harness.domain.to_user.host_workspace import (
    FileMediaQuery,
    HostWorkspaceRead,
    WorkspaceDirectoryError,
    open_host_file,
    read_host_workspace,
)
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentChunk,
    AttachmentDiscarded,
)
from meiva_meta_harness.host.net.browser_origins import (
    Admission,
    Door,
    admit,
    local_browser_origins,
)

from .fixture_files import (
    SAMPLE_ATTACHMENT_ID,
    SAMPLE_ATTACHMENT_NAME,
    sample_attachment_png_bytes,
    write_fixture_home,
    write_fixture_workspace,
)
from .mock_state import FrameQueue, MockClusterState
from .new_agent_options import NEW_AGENT_OPTIONS

_NOT_BUILT = shutil.ignore_patterns("node_modules", ".next", "coverage", "*.test.*")
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
LOGIN_PASSWORD = "fixture-browser-e2e-password"  # noqa: S105 - fixture credential of a throwaway server
_KEEPALIVE_SECONDS = 5.0
_MEDIA_POLL_SECONDS = 0.02
_STARTUP_TIMEOUT_SECONDS = 45.0


_SOCKET_ADDR = TypeAdapter(tuple[str, int])
_CHAT_VIEW_WRITE = TypeAdapter[ChatViewWrite](ChatViewWrite)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return _SOCKET_ADDR.validate_python(object_of(sock.getsockname))[1]


def _node_binary() -> Path:
    found = shutil.which("node")
    if found is None:
        raise RuntimeError("node is required to build and serve ui/web")
    return Path(found).resolve()


def _prebuilt_web(path: Path) -> Path:
    web = path.resolve()
    if (web / ".next" / "BUILD_ID").is_file():
        return web
    raise RuntimeError(f"Prebuilt ui/web path {web} does not contain .next/BUILD_ID")


def _build_web(repo_root: Path, temp_root: Path) -> Path:
    src_web = repo_root / "ui" / "web"
    node_modules = src_web / "node_modules"
    if not node_modules.is_dir():
        raise RuntimeError(f"ui/web/node_modules missing under {src_web}; run `pnpm install`")
    web = temp_root / "ui" / "web"
    shutil.copytree(src_web, web, ignore=_NOT_BUILT)
    (web / "node_modules").symlink_to(node_modules.resolve())
    node = _node_binary()
    env = {
        "HOME": str(temp_root),
        "PATH": f"{node.parent}{os.pathsep}{os.defpath}",
        "NODE_ENV": "production",
        "NEXT_TELEMETRY_DISABLED": "1",
        "MEIVA_TURBOPACK_ROOT": str(repo_root),
    }
    completed = subprocess.run(  # noqa: S603 - fixed local next build command
        [str(node), "node_modules/next/dist/bin/next", "build"],
        cwd=web,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        tail = (completed.stdout + completed.stderr)[-4000:]
        raise RuntimeError(f"`next build` failed (exit {completed.returncode}):\n{tail}")
    return web


type _Authorized = Callable[[Request], bool]


async def _sse_stream(
    request: Request,
    queue: FrameQueue,
    initial_frames: list[str],
    cleanup: object,
    authorized: _Authorized,
    keepalive: bytes,
) -> AsyncIterator[bytes]:
    try:
        for frame in initial_frames:
            yield frame.encode("utf-8")
        while True:
            if await request.is_disconnected() or not authorized(request):
                break
            try:
                frame = await asyncio.wait_for(queue.get(), timeout=_KEEPALIVE_SECONDS)
            except TimeoutError:
                yield keepalive
                continue
            if frame is None:
                break
            yield frame.encode("utf-8")
    finally:
        if callable(cleanup):
            cleanup()


def _path_param(request: Request, name: str) -> str:
    value = object_mapping(request.path_params)[name]
    assert isinstance(value, str), f"expected str path param {name!r}, got {value!r}"
    return value


async def _json_body(request: Request) -> dict[str, object]:
    raw = await request.body()
    if not raw:
        return {}
    loaded = object_of(json.loads, raw.decode("utf-8"))
    return loaded if is_object_dict(loaded) else {}


def _media_query(request: Request) -> FileMediaQuery:
    params = request.query_params
    return FileMediaQuery(
        path=params.get("path", ""),
        source_item_id=params.get("source_item_id"),
        via=params.getlist("via"),
        range=request.headers.get("range"),
        if_range=request.headers.get("if-range"),
        if_none_match=request.headers.get("if-none-match"),
        download=params.get("download") in {"1", "true"},
    )


async def _until_media_served(state: MockClusterState) -> None:
    if state.media_delay_ms > 0:
        await asyncio.sleep(state.media_delay_ms / 1000.0)
    while state.media_held:
        await asyncio.sleep(_MEDIA_POLL_SECONDS)


def _gated(routes: Iterable[Route], authenticate: Callable[[Request], None]) -> APIRouter:
    """The mocked routes behind the host's own sign-in check."""
    router = APIRouter(dependencies=[Depends(authenticate)])
    for route in routes:
        router.add_api_route(route.path, route.endpoint, methods=sorted(route.methods or ()))
    return router


def _core_routes(state: MockClusterState, authorized: _Authorized) -> list[Route]:
    async def agents_get(_request: Request) -> Response:
        state.api_agents_calls += 1
        return JSONResponse({"agents": list(state.agents.values())})

    async def commands_get(_request: Request) -> Response:
        return JSONResponse({"commands": []})

    async def notifications_get(_request: Request) -> Response:
        return JSONResponse({"notifications": [], "unavailable_hosts": []})

    async def attention_focus(_request: Request) -> Response:
        return JSONResponse({"ok": True})

    async def live_agents_stream(request: Request) -> Response:
        queue: FrameQueue = asyncio.Queue()
        state.roster_subscribers.add(queue)
        initial = [state.roster_frame(reset=True)]
        return StreamingResponse(
            _sse_stream(
                request,
                queue,
                initial,
                lambda: state.roster_subscribers.discard(queue),
                authorized,
                b'data: {"type":"ping"}\n\n',
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return [
        Route(routes.AGENTS, agents_get, methods=["GET"]),
        Route(routes.COMMANDS, commands_get, methods=["GET"]),
        Route(routes.NOTIFICATIONS, notifications_get, methods=["GET"]),
        Route(routes.ATTENTION_FOCUS, attention_focus, methods=["POST"]),
        Route(routes.CHAT_LIVE_AGENTS_STREAM, live_agents_stream, methods=["GET"]),
    ]


def _new_agent_routes(state: MockClusterState) -> list[Route]:
    async def create_options(_request: Request) -> Response:
        return JSONResponse(NEW_AGENT_OPTIONS.model_dump(mode="json"))

    async def create_agent(request: Request) -> Response:
        submission = CreateAgentSubmission.model_validate_json(await request.body())
        created = state.create_agent(submission)
        if created is None:
            return JSONResponse({"error": state.create_failure}, status_code=503)
        return JSONResponse(created.model_dump(mode="json"), status_code=201)

    return [
        Route(routes.AGENT_CREATE_OPTIONS, create_options, methods=["GET"]),
        Route(routes.AGENTS, create_agent, methods=["POST"]),
    ]


def _unreachable() -> Response:
    return JSONResponse({"error": "user peer unavailable"}, status_code=503)


def _question_routes(state: MockClusterState) -> list[Route]:
    async def agent_questions(request: Request) -> Response:
        if state.fail_questions:
            return JSONResponse({"error": "questions unavailable"}, status_code=503)
        open_questions = state.open_questions.get(_path_param(request, "agent"), [])
        return JSONResponse(OpenQuestionsFeed(open=open_questions).model_dump(mode="json"))

    async def agent_answers(request: Request) -> Response:
        agent_id = _path_param(request, "agent")
        submission = QuestionSubmission.model_validate_json(await request.body())
        if state.fail_answers:
            state.answer_requests.append((agent_id, submission.operation_key, submission.answers))
            return JSONResponse({"error": "host unavailable"}, status_code=503)
        receipt = state.record_answers(agent_id, submission.operation_key, submission.answers)
        if receipt is None:
            changed = QuestionsChanged(
                code="questions_changed", open=state.open_questions.get(agent_id, [])
            )
            return JSONResponse(changed.model_dump(mode="json"), status_code=409)
        return JSONResponse(receipt)

    return [
        Route(routes.AGENT_QUESTIONS, agent_questions, methods=["GET"]),
        Route(routes.AGENT_QUESTION_ANSWERS, agent_answers, methods=["POST"]),
    ]


def _agent_routes(state: MockClusterState, authorized: _Authorized) -> list[Route]:
    async def agent_timeline(request: Request) -> Response:
        return JSONResponse(state.timeline_page(_path_param(request, "agent")))

    async def agent_stream(request: Request) -> Response:
        agent_id = _path_param(request, "agent")
        queue: FrameQueue = asyncio.Queue()
        subscribers = state.agent_subscribers.setdefault(agent_id, set())
        subscribers.add(queue)
        raw_rev = request.query_params.get("after_rev")
        after_rev = None if raw_rev is None else int(raw_rev)
        state.stream_requests.append((agent_id, after_rev))
        missed = [] if after_rev is None else state.missed_frames(agent_id, after_rev)
        return StreamingResponse(
            _sse_stream(
                request,
                queue,
                [
                    state.run_state_frame(agent_id),
                    state.questions_steps_frame(agent_id),
                    *missed,
                ],
                lambda: subscribers.discard(queue),
                authorized,
                b": keepalive\n\n",
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def agent_steps(request: Request) -> Response:
        steps = state.steps_of(_path_param(request, "agent"))
        return Response(steps.model_dump_json(), media_type="application/json")

    async def agent_commands(_request: Request) -> Response:
        return JSONResponse({"commands": []})

    async def agent_inbox(request: Request) -> Response:
        body = await _json_body(request)
        status, payload = state.answer_send(_path_param(request, "agent"), body)
        return JSONResponse(payload, status_code=status)

    async def agent_fork(request: Request) -> Response:
        body = await _json_body(request)
        status, payload = state.record_fork(_path_param(request, "agent"), body)
        return JSONResponse(payload, status_code=status)

    async def agent_cancel(request: Request) -> Response:
        agent_id, turn_id = _path_param(request, "agent"), _path_param(request, "turn_id")
        state.cancel_requests.append((agent_id, turn_id))
        if state.fail_changes:
            return _unreachable()
        state.finish_turn(agent_id)
        receipt = CancelTurnReceipt(agent=UUID(agent_id), turn_id=turn_id, cancel_requested=True)
        return JSONResponse(receipt.model_dump(mode="json"))

    async def agent_label(request: Request) -> Response:
        submission = LabelSubmission.model_validate_json(await request.body())
        if state.fail_changes:
            return _unreachable()
        return JSONResponse(state.change_label(_path_param(request, "agent"), submission.label))

    async def agent_view(request: Request) -> Response:
        command = _CHAT_VIEW_WRITE.validate_json(await request.body())
        if state.fail_changes:
            return _unreachable()
        return JSONResponse(state.write_chat_view(_path_param(request, "agent"), command))

    return [
        Route(routes.AGENT_TIMELINE, agent_timeline, methods=["GET"]),
        Route(routes.AGENT_STREAM, agent_stream, methods=["GET"]),
        Route(routes.AGENT_STEPS, agent_steps, methods=["GET"]),
        Route(routes.AGENT_COMMANDS, agent_commands, methods=["GET"]),
        Route(routes.AGENT_INBOX, agent_inbox, methods=["POST"]),
        Route(routes.AGENT_FORK, agent_fork, methods=["POST"]),
        Route(routes.AGENT_CANCEL, agent_cancel, methods=["POST"]),
        Route(routes.AGENT_LABEL, agent_label, methods=["POST"]),
        Route(routes.AGENT_VIEW, agent_view, methods=["POST"]),
    ]


async def _attachment_response(state: MockClusterState, request: Request) -> Response:
    attachment_id = _path_param(request, "attachment")
    raw_offset = request.query_params.get("offset", "0")
    if not raw_offset.isdigit():
        return JSONResponse({"error": "invalid offset"}, status_code=400)
    offset = int(raw_offset)
    if attachment_id != SAMPLE_ATTACHMENT_ID:
        agent_id = _path_param(request, "agent")
        try:
            window = state.attachments.read(agent_id, UUID(attachment_id), offset)
        except LookupError:
            return JSONResponse({"error": "attachment not found"}, status_code=404)
        return JSONResponse(window.model_dump(mode="json"))
    payload = sample_attachment_png_bytes()
    if offset > len(payload):
        return JSONResponse({"error": "offset out of range"}, status_code=400)
    await _until_media_served(state)
    return JSONResponse(
        {
            "id": SAMPLE_ATTACHMENT_ID,
            "name": SAMPLE_ATTACHMENT_NAME,
            "size": len(payload),
            "content_type": "image/png",
            "data": base64.b64encode(payload[offset:]).decode("ascii"),
            "next_offset": None,
        }
    )


def _upload_routes(state: MockClusterState) -> list[Route]:
    store = state.attachments

    async def attachment_part(request: Request) -> Response:
        chunk = AttachmentChunk.model_validate_json(await request.body())
        while store.uploads_held:
            await asyncio.sleep(_MEDIA_POLL_SECONDS)
        if store.fail_uploads:
            return _unreachable()
        key = UUID(_path_param(request, "attachment"))
        staged = store.stage(_path_param(request, "agent"), key, chunk)
        return JSONResponse(staged.model_dump(mode="json"))

    async def attachment_discard(request: Request) -> Response:
        store.discard(_path_param(request, "agent"), UUID(_path_param(request, "attachment")))
        return JSONResponse(AttachmentDiscarded().model_dump(mode="json"))

    return [
        Route(routes.AGENT_ATTACHMENT_PARTS, attachment_part, methods=["POST"]),
        Route(routes.AGENT_ATTACHMENT_DISCARD, attachment_discard, methods=["POST"]),
    ]


def _media_route(state: MockClusterState) -> Route:
    policy = LinkedFilePolicy(user_home=state.home, darwin=sys.platform == "darwin")

    async def agent_file_media(request: Request) -> Response:
        await _until_media_served(state)
        query = _media_query(request)
        workspace = state.workspace_of(_path_param(request, "agent"))
        hold = FileHold()
        try:
            opened = await asyncio.to_thread(open_host_file, workspace, query, hold, policy=policy)
            stream = file_stream(opened, query)
        except WorkspaceDirectoryError:
            hold.release()
            empty = fixed_stream(400, b"", "application/octet-stream")
            return Response(b"", status_code=empty.status, media_type=empty.content_type)
        except FileNotFoundError:
            hold.release()
            empty = fixed_stream(404, b"", "application/octet-stream")
            return Response(b"", status_code=empty.status, media_type=empty.content_type)
        except ValueError:
            hold.release()
            empty = fixed_stream(400, b"", "application/octet-stream")
            return Response(b"", status_code=empty.status, media_type=empty.content_type)

        headers = dict(stream.headers)
        headers["Content-Length"] = str(stream.length)

        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in stream.chunks:
                    yield chunk
            finally:
                hold.release()

        return StreamingResponse(
            body(),
            status_code=stream.status,
            media_type=stream.content_type,
            headers=headers,
        )

    return Route(routes.AGENT_FILE_MEDIA, agent_file_media, methods=["GET"])


def _file_routes(state: MockClusterState) -> list[Route]:
    policy = LinkedFilePolicy(user_home=state.home, darwin=sys.platform == "darwin")

    async def agent_workspace_doc(request: Request) -> Response:
        if _path_param(request, "kind") != "to-user":
            return JSONResponse({"error": "document unavailable"}, status_code=404)
        doc_path = state.workspace_of(_path_param(request, "agent")) / "to_user.md"
        stat_info = doc_path.stat()
        modified = datetime.fromtimestamp(stat_info.st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return JSONResponse(
            {"content": doc_path.read_text(encoding="utf-8"), "modified_at": modified}
        )

    async def agent_files(request: Request) -> Response:
        mode: Literal["list", "content"] = (
            "list" if _path_param(request, "mode") == "list" else "content"
        )
        params = request.query_params
        query = HostWorkspaceRead(
            agent=UUID(_path_param(request, "agent")),
            mode=mode,
            path=params.get("path", ""),
            source_item_id=params.get("source_item_id"),
            via=params.getlist("via"),
        )
        try:
            result = await asyncio.to_thread(
                read_host_workspace, state.workspace_of(str(query.agent)), query, policy=policy
            )
        except WorkspaceDirectoryError:
            return JSONResponse({"code": "file_is_directory"}, status_code=400)
        except FileNotFoundError:
            return JSONResponse({"code": "file_not_found"}, status_code=404)
        except ValueError:
            return JSONResponse({"code": "file_invalid_request"}, status_code=400)
        return Response(result.model_dump_json(), media_type="application/json")

    async def agent_attachment(request: Request) -> Response:
        return await _attachment_response(state, request)

    return [
        Route(routes.AGENT_WORKSPACE_DOCUMENT, agent_workspace_doc, methods=["GET"]),
        Route(routes.AGENT_ATTACHMENT, agent_attachment, methods=["GET"]),
        Route(routes.AGENT_FILES, agent_files, methods=["GET"]),
    ]


def _status_routes(state: MockClusterState) -> list[Route]:
    async def status_usage(request: Request) -> Response:
        raw_hours = request.query_params.get("hours", "24")
        hours = int(raw_hours) if raw_hours.isdigit() else 24
        return JSONResponse(state.usage_payload(hours))

    async def status_balances(_request: Request) -> Response:
        return JSONResponse(state.balances_payload())

    async def status_balances_refresh(_request: Request) -> Response:
        state.balance_refresh_calls += 1
        if state.balance_refresh_status == 429:
            return JSONResponse(
                {"error": "rate limited", "code": "rate_limited", "retryable": False},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        return JSONResponse(state.balances_payload())

    return [
        Route(routes.STATUS_USAGE, status_usage, methods=["GET"]),
        Route(routes.STATUS_BALANCES, status_balances, methods=["GET"]),
        Route(routes.STATUS_BALANCES_REFRESH, status_balances_refresh, methods=["POST"]),
    ]


def _sessions(state: MockClusterState, port: int) -> NodeSessions:
    """The host's real sessions, on a clock the test can move ahead."""
    return NodeSessions(
        bearer_digest=sha256(LOGIN_PASSWORD.encode()).hexdigest(),
        browser_origins=local_browser_origins(port),
        now=time.monotonic,
        mint=lambda: new_session_id(SystemRandom()),
        session_db_path=state.home / ".meiva" / "browser_sessions.sqlite3",
        wall_clock=lambda: time.time() + state.clock_offset_s,
    )


def create_proxy_app(state: MockClusterState, next_origin: str, port: int) -> Starlette:
    """Build the single-origin ASGI app serving `/api/*` locally and proxying pages to Next."""
    proxy_clients: list[httpx.AsyncClient] = []

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        async with httpx.AsyncClient(
            base_url=next_origin,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(30.0),
        ) as client:
            proxy_clients.append(client)
            state.loop = asyncio.get_running_loop()
            try:
                yield
            finally:
                state.loop = None
                proxy_clients.clear()

    async def proxy_next(request: Request) -> Response:
        path = request.url.path
        target = f"{path}?{request.url.query}" if request.url.query else path
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP and k.lower() not in {"host", "accept-encoding"}
        }
        headers["host"] = request.headers.get("host", "127.0.0.1")
        req_body = await request.body()
        upstream = await proxy_clients[0].request(
            request.method,
            target,
            headers=headers,
            content=req_body or None,
        )
        out_headers = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower() not in _HOP_BY_HOP and k.lower() != "content-encoding"
        }
        return Response(upstream.content, status_code=upstream.status_code, headers=out_headers)

    pages = APIRouter()
    pages.add_route("/{full_path:path}", proxy_next, methods=["GET", "POST", "HEAD", "OPTIONS"])

    @asynccontextmanager
    async def open_file(
        agent: UUID | int, query: FileMediaQuery, _hint: str | None
    ) -> AsyncGenerator[FileStream]:
        policy = LinkedFilePolicy(user_home=state.home, darwin=sys.platform == "darwin")
        with FileHold() as hold:
            try:
                opened = await asyncio.to_thread(
                    open_host_file, state.workspace_of(str(agent)), query, hold, policy=policy
                )
            except (OSError, ValueError):
                yield fixed_stream(404, b"", "application/octet-stream")
                return
            yield file_stream(opened, query)

    # The host's own door decides who a request is from. Only the configured origins change: listed
    # as a web origin, this address signs in like a page that comes from another computer.
    def door(scheme: str, peer: str | None, headers: Iterable[tuple[str, str]]) -> Admission | None:
        own = local_browser_origins(port)
        return admit(
            scheme,
            peer,
            headers,
            local_origins=() if state.sign_in_required else own,
            web_origins=own if state.sign_in_required else (),
            mcp_origins=(),
        )

    app = FastAPI(lifespan=lifespan)
    sessions = _sessions(state, port)
    mocked = [
        *_core_routes(state, sessions.authorized),
        *_agent_routes(state, sessions.authorized),
        *_question_routes(state),
        *_new_agent_routes(state),
        *_file_routes(state),
        *_upload_routes(state),
        *_status_routes(state),
    ]
    doors = Doors(app, door)
    for router in (
        sessions.router(),
        preview_router(
            sessions.authenticate,
            open_file,
            asyncio.Event(),
            time.monotonic,
            lambda: secrets.token_urlsafe(32),
        ),
        # Before the other file routes: `files/media` would otherwise match `files/{mode}`.
        _gated([_media_route(state)], sessions.authenticate_media),
        _gated(mocked, sessions.authenticate),
        pages,
    ):
        doors.mount(router, Door.PUBLIC_WEB)
    return app


@dataclass(frozen=True, slots=True)
class BrowserE2EHarness:
    """Running single-origin proxy fronting the real built Next.js server."""

    origin: str
    state: MockClusterState
    workspace: Path
    main_csp: str


def _wait_tcp(port: int) -> None:
    deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"Next.js server did not start listening on 127.0.0.1:{port}")


def _wait_ready(origin: str) -> str:
    deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
    last_error: str | None = None
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = client.get(f"{origin}/")
                if resp.status_code == 200:
                    csp = object_of(resp.headers.get, "content-security-policy", "")
                    assert isinstance(csp, str)
                    return csp
                last_error = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                last_error = str(exc)
            time.sleep(0.2)
    raise RuntimeError(f"Single-origin E2E server did not become ready at {origin}: {last_error}")


@contextmanager
def _scratch(repo_root: Path) -> Generator[Path]:
    root = repo_root / "tmp"
    root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="web-browser-e2e-") as made:
        yield Path(made)


@contextmanager
def built_web(repo_root: Path) -> Generator[Path]:
    """Build `ui/web` as it is now into a directory that `start_harness` can serve."""
    with _scratch(repo_root) as temp_root:
        yield _build_web(repo_root, temp_root)


@contextmanager
def start_harness(repo_root: Path, *, prebuilt: Path | None = None) -> Generator[BrowserE2EHarness]:
    """Build or reuse `ui/web`, boot Next.js + single-origin ASGI proxy, and tear down cleanly."""
    with _scratch(repo_root) as temp_root:
        workspace = write_fixture_workspace(temp_root / "workspace")
        home = write_fixture_home(temp_root / "home")
        state = MockClusterState(workspace=workspace, home=home)
        web_dir = _prebuilt_web(prebuilt) if prebuilt else _build_web(repo_root, temp_root)
        next_port = _free_port()
        proxy_port = _free_port()
        node = _node_binary()
        env = {
            "HOME": str(temp_root),
            "PATH": f"{node.parent}{os.pathsep}{os.defpath}",
            "NODE_ENV": "production",
            "NEXT_TELEMETRY_DISABLED": "1",
        }
        next_log_path = temp_root / "next.log"
        next_log = next_log_path.open("wb")
        next_proc = subprocess.Popen(  # noqa: S603 - fixed local next start command
            [
                str(node),
                "node_modules/next/dist/bin/next",
                "start",
                "-H",
                "127.0.0.1",
                "-p",
                str(next_port),
            ],
            cwd=web_dir,
            env=env,
            stdout=next_log,
            stderr=subprocess.STDOUT,
        )
        app = create_proxy_app(state, f"http://127.0.0.1:{next_port}", proxy_port)
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=proxy_port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, name="web-browser-e2e-proxy", daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{proxy_port}"
        try:
            _wait_tcp(next_port)
            main_csp = _wait_ready(origin)
            yield BrowserE2EHarness(
                origin=origin,
                state=state,
                workspace=workspace,
                main_csp=main_csp,
            )
        finally:
            server.should_exit = True
            thread.join(timeout=10.0)
            if next_proc.poll() is None:
                next_proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    next_proc.wait(timeout=10.0)
            if next_proc.poll() is None:
                next_proc.kill()
                next_proc.wait(timeout=5.0)
            next_log.close()
