import asyncio
import contextlib
import json
import logging
import socket
from collections.abc import Callable, Generator, Mapping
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
from .live_chat import OpenConversationStream, OpenRosterStream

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
    public_port: int | None = None
    public_origins: tuple[str, ...] = ()


def _check_ports(port: int, web_upstream_port: int | None, public_port: int | None) -> None:
    named = (("Browser listener", port), ("Web upstream", web_upstream_port))
    for name, value in (*named, ("Public browser", public_port)):
        if value is not None and not 1 <= value <= 65535:
            raise ValueError(f"{name} port must be between 1 and 65535")
    if web_upstream_port == port:
        raise ValueError("Web upstream port must differ from the browser listener port")
    if public_port is not None and public_port in (port, web_upstream_port):
        raise ValueError("Public browser port must differ from the browser and web ports")


def _split_origins(
    port: int, configured: tuple[str, ...], public_port: int | None, *, tls: bool
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The origins of the listener on `port`, and those of the public entry."""
    if tls:
        if public_port is not None:
            raise ValueError("A TLS browser listener already requires a login; remove public_port")
        return tuple(dict.fromkeys(configured)), ()
    # Configured HTTPS origins are how other computers name this Host; plain HTTP ones are loopback.
    public = tuple(dict.fromkeys(o for o in configured if o.startswith("https://")))
    if public and public_port is None:
        raise ValueError(
            f"Browser origins {list(public)} are for other computers, which the local entry on "
            f"port {port} refuses. Set `deploy.public_port` in host.json (or pass --public-port) "
            "and point the tunnel or front proxy at that port, or remove them."
        )
    # A plain listener is loopback only, so its own addresses need no configuration. Every other
    # origin, another local port included, still has to be listed.
    local = (*local_browser_origins(port), *(o for o in configured if o not in public))
    return tuple(dict.fromkeys(local)), public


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
    public_port: int | None = None,
) -> BrowserListenerConfig:
    """The local entry on `port` and, with `public_port`, the public entry.

    A plain `port` is the local entry: loopback only, no login. Other computers reach the Host
    through the public entry, or through `port` itself when it serves TLS; both require a login.
    """
    if (tls_cert_file is None) != (tls_key_file is None):
        raise ValueError("Both TLS files are required when configuring TLS")
    tls = tls_cert_file is not None
    _check_ports(port, web_upstream_port, public_port)
    if not ip_address(host).is_loopback and not tls:
        raise ValueError("A non-loopback browser listener bind requires TLS")
    entry_origins, public_origins = _split_origins(port, browser_origins, public_port, tls=tls)
    return BrowserListenerConfig(
        host=host,
        port=port,
        token_digest=token_digest,
        mint_session=mint_session,
        browser_origins=entry_origins,
        public_port=public_port,
        public_origins=public_origins,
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
    # meiva:note
    # The Host owns the signals and stops its listeners itself. Two entries capturing them would
    # also restore each other's handlers in whatever order they happen to stop.
    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        yield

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
    open_roster: OpenRosterStream | None = None,
    open_file: OpenFileStream | None = None,
    move_command: ServedRoute | None = None,
    local_mcp_router: APIRouter | None = None,
    public: bool = False,
) -> FastAPI:
    """The app of one entry. Only the local one mounts the routes of programs on this computer."""
    local_entry = not public and browser.tls_cert_file is None
    local_routers = (
        (*browser.extra_routers, *(() if local_mcp_router is None else (local_mcp_router,)))
        if local_entry
        else ()
    )
    return build_browser_fastapi_app(
        local_route_caller(routes),
        gateway_token_digest=browser.token_digest,
        monotonic=clock.timers.monotonic,
        wall_clock=lambda: clock.now().timestamp(),
        mint_session=browser.mint_session,
        browser_origins=browser.public_origins if public else browser.browser_origins,
        session_db_path=browser.session_db_path,
        extra_routers=(*local_routers, mcp_router),
        local_entry=local_entry,
        commit_sha=browser.commit_sha,
        web_upstream_port=browser.web_upstream_port,
        updating=browser.updating,
        open_conversation=open_conversation,
        open_roster=open_roster,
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
    open_roster: OpenRosterStream | None = None,
    open_file: OpenFileStream | None = None,
    move_command: ServedRoute | None = None,
    local_mcp_router: APIRouter | None = None,
) -> None:
    if browser is None:
        return
    build = partial(
        build_browser_listener_app,
        browser,
        routes,
        mcp_router=mcp_router,
        clock=clock,
        open_conversation=open_conversation,
        open_roster=open_roster,
        open_file=open_file,
        move_command=move_command,
        local_mcp_router=local_mcp_router,
    )
    release = f"rel-{browser.commit_sha}" if browser.commit_sha is not None else "unknown"

    async def start(
        app: FastAPI, host: str, port: int, cert: Path | None, key: Path | None
    ) -> None:
        config = uvicorn.Config(
            with_release_header(app, release),
            host=host,
            port=port,
            ssl_certfile=None if cert is None else str(cert),
            ssl_keyfile=None if key is None else str(key),
            proxy_headers=False,
            server_header=False,
            log_level="warning",
        )
        server = EmbeddedUvicornServer(config)
        task = tasks.create_task(server.serve(), name=f"agent_host_browser_http:{port}")
        while not server.started:
            if task.done():
                await task
                raise RuntimeError(f"Browser HTTP listener failed to bind {host}:{port}")
            await asyncio.sleep(0.01)
        _ = listeners.push_async_callback(stop_browser_server, server, task)
        _log.info("Agent Host browser HTTP ready on %s:%s", host, port)

    await start(
        await asyncio.to_thread(build),
        browser.host,
        browser.port,
        browser.tls_cert_file,
        browser.tls_key_file,
    )
    if browser.public_port is not None:
        app = await asyncio.to_thread(partial(build, public=True))
        await start(app, "127.0.0.1", browser.public_port, None, None)
