"""FastAPI application for the resident `meiva-root` control-plane daemon."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import Annotated, Final

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, TypeAdapter, ValidationError
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException

from base.api_contracts.host.root import (
    ROOT_ACTIVATE_PATH,
    ROOT_RELEASE_ID_HEADER,
    ROOT_RELEASE_SHA_HEADER,
    ROOT_STAGE_PATH,
    ROOT_START_PATH,
    ROOT_STATUS_PATH,
    ROOT_STOP_PATH,
    RootActivateReply,
    RootActivateRequest,
    RootErrorReply,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootStageReply,
    RootStatusReply,
)
from base.host.net.auth import verify_bearer
from base.native_process.loaded_commit import read_release_record
from meiva_meta_harness.host_deploy import GitSha, HostLayout, validate_release_id

from .config import LiveConfig, read_bearer_token
from .lifecycle import (
    RootEffects,
    activate_release,
    get_root_status,
    start_services,
    stop_services,
)

DEFAULT_MAX_ARCHIVE_BYTES: Final[int] = 512 * 1024 * 1024
_SHA_ADAPTER: TypeAdapter[str] = TypeAdapter(GitSha)


def _error_response(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=RootErrorReply(error=message).model_dump(mode="json"),
    )


async def _parse_json_body[TModel: BaseModel](
    request: Request, model: type[TModel], *, allow_empty: bool = False
) -> TModel:
    raw = await request.body()
    if not raw.strip():
        if allow_empty:
            return model.model_validate({})
        raise HTTPException(status_code=400, detail="request body is required")
    try:
        return model.model_validate_json(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=f"invalid request body: {exc}") from exc


async def _run_serialized(
    lock: asyncio.Lock,
    work: Callable[[], Awaitable[JSONResponse]],
) -> JSONResponse:
    if lock.locked():
        return _error_response(409, "another root operation is already in flight")
    async with lock:
        return await work()


def _parse_stage_headers(request: Request) -> tuple[str, str]:
    raw_id = (request.headers.get(ROOT_RELEASE_ID_HEADER) or "").strip()
    raw_sha = (request.headers.get(ROOT_RELEASE_SHA_HEADER) or "").strip()
    if not raw_id:
        raise HTTPException(status_code=400, detail=f"missing {ROOT_RELEASE_ID_HEADER} header")
    if not raw_sha:
        raise HTTPException(status_code=400, detail=f"missing {ROOT_RELEASE_SHA_HEADER} header")
    try:
        release_id = validate_release_id(raw_id)
        sha = _SHA_ADAPTER.validate_python(raw_sha)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return release_id, sha


async def _write_stream_bounded(
    request: Request,
    fd: int,
    *,
    max_archive_bytes: int,
) -> int:
    total = 0
    with os.fdopen(fd, "wb") as handle:
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_archive_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"release archive exceeds {max_archive_bytes} bytes",
                )
            _ = handle.write(chunk)
    return total


async def _stream_archive_to_file(
    request: Request,
    staging_dir: Path,
    *,
    max_archive_bytes: int,
) -> Path:
    staging_dir.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=staging_dir, prefix="upload-", suffix=".tar.gz")
    archive_path = Path(temp_name)
    try:
        total = await _write_stream_bounded(request, fd, max_archive_bytes=max_archive_bytes)
    except BaseException:
        archive_path.unlink(missing_ok=True)
        raise
    if total == 0:
        archive_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="release archive body is empty")
    return archive_path


def _make_auth_dependency(host_home: Path) -> Callable[[Request], None]:
    def require_auth(request: Request) -> None:
        expected = read_bearer_token(host_home)
        if expected is None:
            raise HTTPException(status_code=503, detail="meiva.token unavailable")
        if not verify_bearer(request.headers.get("authorization"), expected):
            raise HTTPException(status_code=401, detail="unauthorized")

    return require_auth


def _stage_response(
    live: LiveConfig,
    *,
    effects: RootEffects,
    archive_path: Path,
    release_id: str,
    sha: str,
    include_bridges: bool,
) -> JSONResponse:
    try:
        outcome = effects.stage_fn(
            archive_path=archive_path,
            release_id=release_id,
            sha=sha,
            include_bridges=include_bridges,
            config=live.wanted(),
            run_subprocess=effects.run_subprocess,
            steps=effects.stage_steps,
        )
    except ValueError as exc:
        reply = RootStageReply(
            node=live.running.node, ok=False, release_id=release_id, sha=sha, error=str(exc)
        )
        return JSONResponse(status_code=400, content=reply.model_dump(mode="json"))
    except Exception as exc:
        reply = RootStageReply(
            node=live.running.node, ok=False, release_id=release_id, sha=sha, error=str(exc)
        )
        return JSONResponse(status_code=500, content=reply.model_dump(mode="json"))
    reply = RootStageReply(
        node=live.running.node,
        ok=True,
        release_id=outcome.release_id,
        sha=outcome.sha,
        staged_bridges=outcome.staged_bridges,
    )
    return JSONResponse(status_code=200, content=reply.model_dump(mode="json"))


def _reply_json(reply: RootLifecycleReply | RootActivateReply) -> JSONResponse:
    status_code = 200 if reply.ok else 500
    return JSONResponse(status_code=status_code, content=reply.model_dump(mode="json"))


def _runs_another_commit(host_home: Path, release_id: str, root_sha: str | None) -> bool:
    record = read_release_record(HostLayout(host_home).releases_dir / release_id)
    return root_sha is not None and record is not None and record.commit != root_sha


def _register_routes(
    app: FastAPI,
    live: LiveConfig,
    *,
    effects: RootEffects,
    root_pid: int,
    root_sha: str | None,
    lock: asyncio.Lock,
    max_archive_bytes: int,
    request_exit: Callable[[], None],
) -> None:
    host_home = live.running.host_home
    router = APIRouter(dependencies=[Depends(_make_auth_dependency(host_home))])
    staging_dir = HostLayout(host_home).deploy_staging_dir

    @router.get(ROOT_STATUS_PATH, response_model=RootStatusReply)
    async def handle_status() -> JSONResponse:
        reply = await asyncio.to_thread(
            get_root_status, live.running, effects=effects, root_pid=root_pid, root_sha=root_sha
        )
        return JSONResponse(status_code=200, content=reply.model_dump(mode="json"))

    @router.post(ROOT_STOP_PATH, response_model=RootLifecycleReply)
    async def handle_stop(request: Request) -> JSONResponse:
        req = await _parse_json_body(request, RootLifecycleRequest, allow_empty=True)

        async def work() -> JSONResponse:
            reply = await asyncio.to_thread(stop_services, live.running, req, effects=effects)
            return _reply_json(reply)

        return await _run_serialized(lock, work)

    @router.post(ROOT_START_PATH, response_model=RootLifecycleReply)
    async def handle_start(request: Request) -> JSONResponse:
        req = await _parse_json_body(request, RootLifecycleRequest, allow_empty=True)

        async def work() -> JSONResponse:
            reply = await asyncio.to_thread(start_services, live, req, effects=effects)
            return _reply_json(reply)

        return await _run_serialized(lock, work)

    @router.post(ROOT_STAGE_PATH, response_model=RootStageReply)
    async def handle_stage(
        request: Request,
        *,
        include_bridges: Annotated[bool, Query()] = True,
    ) -> JSONResponse:
        release_id, sha = _parse_stage_headers(request)

        async def work() -> JSONResponse:
            archive_path = await _stream_archive_to_file(
                request, staging_dir, max_archive_bytes=max_archive_bytes
            )
            try:
                return await asyncio.to_thread(
                    _stage_response,
                    live,
                    effects=effects,
                    archive_path=archive_path,
                    release_id=release_id,
                    sha=sha,
                    include_bridges=include_bridges,
                )
            finally:
                with contextlib.suppress(OSError):
                    archive_path.unlink(missing_ok=True)

        return await _run_serialized(lock, work)

    @router.post(ROOT_ACTIVATE_PATH, response_model=RootActivateReply)
    async def handle_activate(request: Request) -> JSONResponse:
        req = await _parse_json_body(request, RootActivateRequest)

        async def work() -> JSONResponse:
            reply = await asyncio.to_thread(activate_release, live, req, effects=effects)
            response = _reply_json(reply)
            if reply.ok and _runs_another_commit(host_home, reply.release_id, root_sha):
                # Runs after the reply is sent; the service manager then starts the
                # interpreter under `current` again.
                response.background = BackgroundTask(request_exit)
            return response

        return await _run_serialized(lock, work)

    app.include_router(router)


def build_app(
    live: LiveConfig,
    *,
    effects: RootEffects,
    root_pid: int,
    root_sha: str | None,
    request_exit: Callable[[], None],
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
) -> FastAPI:
    """Create the authenticated `meiva-root` FastAPI application.

    `live.running` starts as what `host.json` said when this process began: it is what the services
    run on unless the file was edited before. `request_exit` is called after a successful activation of a commit other than
    `root_sha` has been answered.
    """

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield

    app = FastAPI(
        title="meiva-root",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error_response(exc.status_code, str(exc.detail))

    lock = asyncio.Lock()
    _register_routes(
        app,
        live,
        effects=effects,
        root_pid=root_pid,
        root_sha=root_sha,
        lock=lock,
        max_archive_bytes=max_archive_bytes,
        request_exit=request_exit,
    )
    return app


def build_server(
    live: LiveConfig,
    *,
    effects: RootEffects,
    root_pid: int,
    root_sha: str | None,
    host: str,
    port: int,
) -> uvicorn.Server:
    """Create the server that exits gracefully once it has activated newer code."""

    def request_exit() -> None:
        server.should_exit = True

    app = build_app(
        live,
        effects=effects,
        root_pid=root_pid,
        root_sha=root_sha,
        request_exit=request_exit,
    )
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, access_log=False))
    return server


__all__ = ["DEFAULT_MAX_ARCHIVE_BYTES", "build_app", "build_server"]
