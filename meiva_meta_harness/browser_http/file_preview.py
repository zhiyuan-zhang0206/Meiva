"""The browser gateway alone mints site URLs and applies the opaque iframe policy.

A bearer URL authorizes reads of one Agent's workspace, or just the containing
directory for an outside entry. The owner checks containment on every open.
"""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Annotated
from urllib.parse import quote, unquote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import UUID7

from base.api_contracts.runtime_event import AgentAlias
from meiva_meta_harness.domain.to_user.file_stream import (
    SITE_ENTRY_HEADER,
    SITE_ROOT_HEADER,
    FileStream,
    condition_stream,
)
from meiva_meta_harness.domain.to_user.host_links import written_path
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery, HostFileTarget

from .contracts.routes import AGENT_PREVIEW_TOKEN, PREVIEW_FILE, PREVIEW_ROOT
from .doors import admission_of
from .file_media import FileResponse, OpenFileStream, file_conditions
from .html_bridge import HTML_BRIDGE

# A reading session can stay open; abandoned tabs must not accumulate indefinitely.
_IDLE_SECONDS = 30 * 60
_CAPACITY = 256
_HTML = {".html", ".htm"}
_MEDIA_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
}


@dataclass(frozen=True)
class _Site:
    agent: UUID | int
    host: str | None
    entry: FileMediaQuery


class _Sites:
    def __init__(self, now: Callable[[], float], mint: Callable[[], str]) -> None:
        self.now = now
        self.mint = mint
        self.entries: OrderedDict[str, tuple[float, _Site]] = OrderedDict()

    def issue(self, site: _Site) -> str:
        token = self.mint()
        self.entries[token] = self.now() + _IDLE_SECONDS, site
        if len(self.entries) > _CAPACITY:
            _ = self.entries.popitem(last=False)
        return token

    def visit(self, token: str) -> _Site:
        now = self.now()
        grant = self.entries.pop(token, None)
        if grant is None or grant[0] <= now:
            raise HTTPException(403, "Preview unavailable", headers={"Cache-Control": "no-store"})
        self.entries[token] = now + _IDLE_SECONDS, grant[1]
        return grant[1]


def _require_file_link(href: str) -> None:
    """Refuse at the gateway what no Host opens as a file link."""
    try:
        _ = written_path(href)
    except ValueError as exc:
        raise HTTPException(404, "Invalid preview path") from exc


def _prefix(token: str) -> str:
    return f"{PREVIEW_ROOT}/{token}/"


def _policy(prefix: str) -> str:
    return (
        "sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox; "
        "default-src 'none'; "
        f"script-src 'unsafe-inline' 'unsafe-eval' blob: data: {prefix}; "
        f"style-src 'unsafe-inline' blob: data: {prefix}; "
        f"img-src data: blob: http: https: {prefix}; "
        f"font-src data: blob: http: https: {prefix}; "
        f"media-src data: blob: {prefix}; "
        f"connect-src {prefix}; "
        "form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
    )


async def _slice(stream: FileStream, start: int, stop: int) -> AsyncIterator[bytes]:
    # Ranges address the augmented document, including ranges wholly inside the bridge.
    offset = 0
    if start < stream.length:
        async for block in stream.chunks:
            end = offset + len(block)
            if end > start:
                yield block[max(0, start - offset) : stop - offset]
            if end >= stop:
                return
            offset = end
    if stop > stream.length:
        yield HTML_BRIDGE[max(0, start - stream.length) : stop - stream.length]


def _represent(stream: FileStream, suffix: str, prefix: str, query: FileMediaQuery) -> FileStream:
    if stream.status not in (200, 206, 304, 416):
        return stream
    headers = {
        **stream.headers,
        "Content-Disposition": "inline",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    _ = headers.pop(SITE_ENTRY_HEADER, None)
    _ = headers.pop(SITE_ROOT_HEADER, None)
    if suffix in _HTML:
        headers["Content-Security-Policy"] = _policy(prefix)
        headers["ETag"] = headers["ETag"].removesuffix('"') + '-preview-v2"'
        return condition_stream(
            query,
            "text/html; charset=utf-8",
            headers,
            stream.length + len(HTML_BRIDGE),
            lambda start, stop: _slice(stream, start, stop),
        )
    # SVG in a standalone tab is an active document on the application's origin.
    headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
    headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    headers["Access-Control-Allow-Origin"] = "*"
    content_type = _MEDIA_TYPES.get(suffix, stream.content_type)
    return FileStream(stream.status, content_type, stream.length, stream.chunks, headers)


def preview_router(
    authenticate: Callable[[Request], None],
    open_file: OpenFileStream | None,
    updating: asyncio.Event,
    now: Callable[[], float],
    mint: Callable[[], str],
) -> APIRouter:
    router = APIRouter()
    sites = _Sites(now, mint)

    def available() -> OpenFileStream:
        if open_file is None or updating.is_set():
            raise HTTPException(503, "Host files are unavailable")
        return open_file

    @router.post(AGENT_PREVIEW_TOKEN, dependencies=[Depends(authenticate)])
    async def issue(
        agent: UUID7 | AgentAlias,
        target: HostFileTarget,
        host: Annotated[str | None, Query(max_length=128)] = None,
    ) -> Response:
        _require_file_link(target.path)
        entry = FileMediaQuery(
            path=target.path, source_item_id=target.source_item_id, via=target.via, site_root=""
        )
        async with available()(agent, entry, host) as stream:
            if stream.status != 200:
                raise HTTPException(stream.status, "Cannot open preview")
            path = PurePosixPath(unquote(stream.headers[SITE_ENTRY_HEADER]))
            root = unquote(stream.headers[SITE_ROOT_HEADER])
            entry = entry.model_copy(update={"site_root": root})
        if path.suffix.lower() not in _HTML:
            raise HTTPException(404, "Expected an HTML file")
        base = str(path.parent) if path.is_absolute() else ""
        token = sites.issue(_Site(agent, host, entry))
        url = _prefix(token) + quote(path.name if base else str(path))
        return JSONResponse(
            {"token": token, "url": url, "base_path": base}, headers={"Cache-Control": "no-store"}
        )

    @router.get(PREVIEW_FILE)
    async def resource(request: Request, token: str, rel_path: str) -> Response:
        if len(rel_path) > 2048 or any(part in {"", ".", ".."} for part in rel_path.split("/")):
            raise HTTPException(404, "Invalid preview path")
        # The router has decoded the name, so it is a literal one.
        _require_file_link(quote(rel_path))
        site = sites.visit(token)
        origin = admission_of(request).origin
        if origin is None:
            raise HTTPException(403, "Invalid preview origin")
        suffix = PurePosixPath(rel_path).suffix.lower()
        raw = site.entry.model_copy(update={"path": rel_path})
        query = file_conditions(request, raw)
        async with AsyncExitStack() as stack:
            stream = await stack.enter_async_context(
                available()(site.agent, raw if suffix in _HTML else query, site.host)
            )
            reply = _represent(stream, suffix, origin + _prefix(token), query)
            return FileResponse(reply, stack.pop_all())

    return router
