import asyncio
import contextlib
import json
import logging
import socket
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from ipaddress import ip_address
from pathlib import Path

import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException, Response
from pydantic import TypeAdapter, ValidationError
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

from base.api_contracts.conversation.open_question import QuestionsChanged
from base.clock import Clock
from base.daemon.health import RouteHandler
from base.daemon.http_transport import ServedRoute
from meiva_meta_harness.browser_http.contracts.session import BrowserError
from meiva_meta_harness.browser_http.contracts.user_capability import HostLocalAction
from meiva_meta_harness.host.net.browser_origins import local_browser_origins

from .app import CallHost, build_browser_fastapi_app, with_release_header
from .file_media import AnswerCutShortError, OpenFileStream
from .live_chat import OpenConversationStream

_log = logging.getLogger(__name__)
_SHUTDOWN_TIMEOUT_S = 5.0
_SHUTDOWN_POLL_S = 0.05
# Enough for any error a Host route writes; a longer body is not one.
_LOGGED_FAILURE_BYTES = 1000


@dataclass(frozen=True, slots=True)
class BrowserListenerConfig:
    host: str
    port: int
    token_digest: str
    mint_session: Callable[[], str]
    session_db_path: Path
    browser_origins: tuple[str, ...] = ()
    tls_cert_file: Path | None = None
    tls_key_file: Path | None = None
    extra_routers: tuple[APIRouter, ...] = ()
    commit_sha: str | None = None
    web_upstream_port: int | None = None
    updating: asyncio.Event | None = None


def build_browser_listener(
    *,
    host: str,
    port: int,
    token_digest: str,
    mint_session: Callable[[], str],
    browser_origins: tuple[str, ...] = (),
    session_db_path: Path,
    tls_cert_file: Path | None = None,
    tls_key_file: Path | None = None,
    extra_routers: tuple[APIRouter, ...] = (),
    commit_sha: str | None = None,
    web_upstream_port: int | None = None,
) -> BrowserListenerConfig:
    if port < 1 or port > 65535:
        raise ValueError("Browser listener port must be between 1 and 65535")
    if web_upstream_port is not None and not 1 <= web_upstream_port <= 65535:
        raise ValueError("Web upstream port must be between 1 and 65535")
    if web_upstream_port == port:
        raise ValueError("Web upstream port must differ from the browser listener port")
    tls = tls_cert_file is not None and tls_key_file is not None
    if (tls_cert_file is None) != (tls_key_file is None):
        raise ValueError("Both TLS files are required when configuring TLS")
    if not ip_address(host).is_loopback and not tls:
        raise ValueError("A non-loopback browser listener bind requires TLS")
    # A plain listener is loopback only, so its own addresses need no configuration. Every other
    # origin, another local port included, still has to be listed.
    local_origins = () if tls else local_browser_origins(port)
    return BrowserListenerConfig(
        host=host,
        port=port,
        token_digest=token_digest,
        mint_session=mint_session,
        browser_origins=tuple(dict.fromkeys((*local_origins, *browser_origins))),
        session_db_path=session_db_path,
        tls_cert_file=tls_cert_file,
        tls_key_file=tls_key_file,
        extra_routers=extra_routers,
        commit_sha=commit_sha,
        web_upstream_port=web_upstream_port,
    )


_BROWSER_CONFLICT: TypeAdapter[BrowserError | QuestionsChanged] = TypeAdapter(
    BrowserError | QuestionsChanged
)


def _browser_failure(status: int, body: bytes) -> bytes:
    try:
        reply = (
            _BROWSER_CONFLICT.validate_json(body)
            if status == 409
            else BrowserError.model_validate_json(body)
        )
    except ValidationError:
        reply = BrowserError(error="Host request failed")
    return reply.model_dump_json(exclude_none=isinstance(reply, BrowserError)).encode()


def local_route_caller(routes: Mapping[tuple[str, str], RouteHandler]) -> CallHost:
    async def call_host(path: HostLocalAction, payload: dict[str, object]) -> Response:
        handler = routes.get(("POST", f"/host-local/{path}"))
        if handler is None:
            raise HTTPException(503, "Local agent host is unavailable")
        status_code, body, content_type = await handler(json.dumps(payload).encode())
        if (
            status_code == 401
            or 300 <= status_code < 400
            or (status_code < 400 and content_type.partition(";")[0] != "application/json")
        ):
            _log.warning("Host action %s gave an unusable reply (HTTP %d)", path, status_code)
            raise HTTPException(503, "Local agent host is unavailable")
        # A user call records its own refusal, with the action and Agent.
        if status_code >= 500 and path != "user-scoped":
            reason = body[:_LOGGED_FAILURE_BYTES].decode(errors="replace")
            _log.warning("Host action %s failed (HTTP %d): %s", path, status_code, reason)
        if status_code >= 400:
            body = _browser_failure(status_code, body)
        return Response(
            body,
            status_code=status_code,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    return call_host


def _not_a_cut_answer(record: logging.LogRecord) -> bool:
    """A filter for uvicorn's error log, where every exception of the app is a program error."""
    return not (record.exc_info and isinstance(record.exc_info[1], AnswerCutShortError))


class EmbeddedUvicornServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        return

    async def serve(self, sockets: list[socket.socket] | None = None) -> None:
        logging.getLogger("uvicorn.error").addFilter(_not_a_cut_answer)
        # uvicorn logs why it cannot listen and then exits the process, past the Host's own cleanup.
        try:
            await super().serve(sockets)
        except SystemExit as error:
            raise RuntimeError(
                f"the browser listener could not start on {self.config.host}:{self.config.port}; "
                "another program may use the port"
            ) from error


def _streaming(connection: object) -> bool:
    """The answer has begun and its end is not known: a file, a live chat or a proxied page."""
    if not isinstance(connection, (H11Protocol, HttpToolsProtocol)):
        return False
    cycle = connection.cycle
    # A connection that has asked nothing yet has no cycle, whatever its type says.
    return bool(cycle and cycle.response_started and not cycle.response_complete)


async def stop_browser_server(
    server: uvicorn.Server, task: asyncio.Task[None], *, drain_s: float = _SHUTDOWN_TIMEOUT_S
) -> None:
    """Cut the streams, give other answers `drain_s` to finish, then cut those too.

    A cut connection is what a browser that went away looks like: the answer ends and releases what
    it holds, also when its reader had paused and nothing could be written.
    """
    server.should_exit = True
    state = server.server_state
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(drain_s):
            while not task.done():
                for connection in filter(_streaming, tuple(state.connections)):
                    connection.transport.abort()
                _ = await asyncio.wait({task}, timeout=_SHUTDOWN_POLL_S)
    for connection in tuple(state.connections):
        connection.transport.abort()
    requests = tuple(state.tasks)
    for request in requests:
        _ = request.cancel()
    _ = await asyncio.gather(*requests, return_exceptions=True)
    await task


def build_browser_listener_app(
    browser: BrowserListenerConfig,
    routes: Mapping[tuple[str, str], RouteHandler],
    *,
    mcp_router: APIRouter,
    clock: Clock,
    open_conversation: OpenConversationStream | None = None,
    open_file: OpenFileStream | None = None,
    move_command: ServedRoute | None = None,
) -> FastAPI:
    return build_browser_fastapi_app(
        local_route_caller(routes),
        gateway_token_digest=browser.token_digest,
        monotonic=clock.timers.monotonic,
        wall_clock=lambda: clock.now().timestamp(),
        mint_session=browser.mint_session,
        browser_origins=browser.browser_origins,
        session_db_path=browser.session_db_path,
        extra_routers=(*browser.extra_routers, mcp_router),
        commit_sha=browser.commit_sha,
        web_upstream_port=browser.web_upstream_port,
        updating=browser.updating,
        open_conversation=open_conversation,
        open_file=open_file,
        move_command=move_command,
    )


async def maybe_start_browser_server(
    tasks: asyncio.TaskGroup,
    listeners: AsyncExitStack,
    browser: BrowserListenerConfig | None,
    routes: Mapping[tuple[str, str], RouteHandler],
    *,
    mcp_router: APIRouter,
    clock: Clock,
    open_conversation: OpenConversationStream | None = None,
    open_file: OpenFileStream | None = None,
    move_command: ServedRoute | None = None,
) -> None:
    if browser is None:
        return
    app = await asyncio.to_thread(
        partial(
            build_browser_listener_app,
            browser,
            routes,
            mcp_router=mcp_router,
            clock=clock,
            open_conversation=open_conversation,
            open_file=open_file,
            move_command=move_command,
        )
    )
    release = f"rel-{browser.commit_sha}" if browser.commit_sha is not None else "unknown"
    config = uvicorn.Config(
        with_release_header(app, release),
        host=browser.host,
        port=browser.port,
        ssl_certfile=None if browser.tls_cert_file is None else str(browser.tls_cert_file),
        ssl_keyfile=None if browser.tls_key_file is None else str(browser.tls_key_file),
        proxy_headers=False,
        server_header=False,
        log_level="warning",
    )
    server = EmbeddedUvicornServer(config)
    task = tasks.create_task(server.serve(), name="agent_host_browser_http")
    while not server.started:
        if task.done():
            await task
            raise RuntimeError(
                f"Browser HTTP listener failed to bind {browser.host}:{browser.port}"
            )
        await asyncio.sleep(0.01)
    _ = listeners.push_async_callback(stop_browser_server, server, task)
    _log.info("Agent Host browser HTTP ready on %s:%s", browser.host, browser.port)
