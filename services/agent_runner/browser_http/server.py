import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

import uvicorn
from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import JSONResponse

from base.clock import Clock
from base.daemon.health import RouteHandler

from .app import CallHost, create_browser_app
from .live_labels import LiveChatLabels

_log = logging.getLogger(__name__)
_SHUTDOWN_TIMEOUT_S = 5.0


@dataclass(frozen=True, slots=True)
class BrowserListenerConfig:
    host: str
    port: int
    token_digest: str
    mint_session: Callable[[], str]
    browser_origins: tuple[str, ...] = ()
    session_db_path: Path | None = None
    live_chat_labels: LiveChatLabels | None = None
    tls_cert_file: Path | None = None
    tls_key_file: Path | None = None
    extra_routers: tuple[APIRouter, ...] = ()
    commit_sha: str | None = None
    web_upstream_port: int | None = None


def build_browser_listener(
    *,
    host: str,
    port: int,
    token_digest: str,
    mint_session: Callable[[], str],
    browser_origins: tuple[str, ...] = (),
    session_db_path: Path | None = None,
    live_chat_labels: LiveChatLabels | None = None,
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
    return BrowserListenerConfig(
        host=host,
        port=port,
        token_digest=token_digest,
        mint_session=mint_session,
        browser_origins=browser_origins,
        session_db_path=session_db_path,
        live_chat_labels=live_chat_labels,
        tls_cert_file=tls_cert_file,
        tls_key_file=tls_key_file,
        extra_routers=extra_routers,
        commit_sha=commit_sha,
        web_upstream_port=web_upstream_port,
    )


def local_route_caller(routes: Mapping[tuple[str, str], RouteHandler]) -> CallHost:
    async def call_host(path: str, payload: dict[str, object]) -> Response:
        handler = routes.get(("POST", f"/host-local/{path}"))
        if handler is None:
            raise HTTPException(503, "Local agent host is unavailable")
        status_code, body, content_type = await handler(json.dumps(payload).encode())
        if status_code == 403 and body == b'{"error":"operator peer proof refused"}':
            return JSONResponse({"code": "request_verification_failed"}, status_code=403)
        if (
            content_type.partition(";")[0] != "application/json"
            or status_code in {401, 403}
            or 300 <= status_code < 400
            or status_code >= 500
        ):
            raise HTTPException(503, "Local agent host is unavailable")
        return Response(
            body,
            status_code=status_code,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    return call_host


class _EmbeddedUvicornServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        return


async def _stop_browser_server(server: uvicorn.Server, task: asyncio.Task[None]) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=_SHUTDOWN_TIMEOUT_S)
    except TimeoutError:
        server.force_exit = True
        _ = task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def maybe_start_browser_server(
    tasks: asyncio.TaskGroup,
    listeners: AsyncExitStack,
    browser: BrowserListenerConfig | None,
    routes: Mapping[tuple[str, str], RouteHandler],
    *,
    clock: Clock,
) -> None:
    if browser is None:
        return
    app = create_browser_app(
        local_route_caller(routes),
        gateway_token_digest=browser.token_digest,
        monotonic=clock.timers.monotonic,
        wall_clock=lambda: clock.now().timestamp(),
        mint_session=browser.mint_session,
        live_chat_labels=browser.live_chat_labels,
        browser_origins=browser.browser_origins,
        session_db_path=browser.session_db_path,
        extra_routers=browser.extra_routers,
        commit_sha=browser.commit_sha,
        web_upstream_port=browser.web_upstream_port,
    )
    config = uvicorn.Config(
        app,
        host=browser.host,
        port=browser.port,
        ssl_certfile=None if browser.tls_cert_file is None else str(browser.tls_cert_file),
        ssl_keyfile=None if browser.tls_key_file is None else str(browser.tls_key_file),
        proxy_headers=False,
        server_header=False,
        log_level="warning",
    )
    server = _EmbeddedUvicornServer(config)
    task = tasks.create_task(server.serve(), name="agent_host_browser_http")
    while not server.started:
        if task.done():
            await task
            raise RuntimeError(
                f"Browser HTTP listener failed to bind {browser.host}:{browser.port}"
            )
        await asyncio.sleep(0.01)
    _ = listeners.push_async_callback(_stop_browser_server, server, task)
    _log.info("Agent Host browser HTTP ready on %s:%s", browser.host, browser.port)
