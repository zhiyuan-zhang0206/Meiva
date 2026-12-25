"""An HTTP answer that sends one host file in pieces, with `Range` support."""

import asyncio
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from .host_workspace import FileMediaQuery, OpenedFile, file_version, passive_content_type

# How much of a file is held in memory at a time, per viewer.
CHUNK_BYTES = 256 << 10
_ENTITY_TAG = re.compile(r'(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")')
_HTML_SUFFIXES = frozenset({".html", ".htm"})
_HTML_PREVIEW_CSP = (
    "sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox; "
    "default-src 'none'; "
    "script-src 'unsafe-inline' 'unsafe-eval' blob: data:; "
    "style-src 'unsafe-inline' blob: data:; "
    "img-src data: blob: http: https:; "
    "font-src data: http: https:; "
    "media-src data: blob:; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'self'"
)


def _is_html_preview(name: str, query: FileMediaQuery) -> bool:
    return query.preview and not query.download and Path(name).suffix.lower() in _HTML_SUFFIXES


@dataclass(frozen=True, slots=True)
class FileStream:
    status: int
    content_type: str
    length: int
    chunks: AsyncIterator[bytes]
    headers: Mapping[str, str] = field(default_factory=dict[str, str])


async def _only(body: bytes) -> AsyncIterator[bytes]:
    if body:
        yield body


def fixed_stream(
    status: int, body: bytes, content_type: str, headers: Mapping[str, str] | None = None
) -> FileStream:
    return FileStream(status, content_type, len(body), _only(body), headers or {})


class RangeNotSatisfiableError(ValueError):
    pass


def _bounds(header: str) -> tuple[int | None, int | None] | None:
    """The first and last byte a `bytes=first-last` header names; None if it is not one range."""
    if not header.startswith("bytes="):
        return None
    first, dash, last = header.removeprefix("bytes=").strip().partition("-")
    if not dash or not all(part == "" or part.isdecimal() for part in (first, last)):
        return None
    return (int(first) if first else None), (int(last) if last else None)


def byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The `[start, stop)` a single-range `Range` header asks for, or None for the whole file.

    A header that is not served here (another unit, several ranges, bad syntax) is ignored, as
    HTTP allows.
    """
    match None if header is None else _bounds(header):
        case (None, None) | None:
            return None
        case (None, int(suffix)):
            if suffix == 0 or size == 0:
                raise RangeNotSatisfiableError(header)
            return max(size - suffix, 0), size
        case (int(start), last):
            if last is not None and last < start:
                return None
            if start >= size:
                raise RangeNotSatisfiableError(header)
            return start, size if last is None else min(last + 1, size)


class FileChangedError(ConnectionError):
    """The file is no longer the version its answer names, so the rest cannot be sent."""


def _block(opened: OpenedFile, size: int, offset: int) -> bytes:
    block, info = opened.file.read(size, offset)
    if not block or file_version(info) != opened.version:
        raise FileChangedError("the file changed while it was sent")
    return block


async def _read(opened: OpenedFile, start: int, stop: int) -> AsyncIterator[bytes]:
    offset = start
    while offset < stop:
        block = await asyncio.to_thread(_block, opened, min(CHUNK_BYTES, stop - offset), offset)
        offset += len(block)
        yield block


def _already_has(if_none_match: str | None, etag: str) -> bool:
    if if_none_match is None:
        return False
    return if_none_match.strip() == "*" or etag in _ENTITY_TAG.findall(if_none_match)


def _headers(
    opened: OpenedFile, content_type: str, *, download: bool, html_preview: bool
) -> dict[str, str]:
    # Only passive types or sandboxed HTML previews are shown inline: this answer comes from the
    # web UI's own origin.
    save = download or (not html_preview and content_type == "application/octet-stream")
    disposition = "attachment" if save else "inline"
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-cache",
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(opened.name, safe='')}",
        "Cross-Origin-Resource-Policy": "same-origin",
        "ETag": f'"{opened.version}"',
        "X-Content-Type-Options": "nosniff",
    }
    if html_preview:
        headers["Content-Security-Policy"] = _HTML_PREVIEW_CSP
    return headers


def file_stream(opened: OpenedFile, query: FileMediaQuery) -> FileStream:
    """Answer `query` from an open file; its hold must outlive the reading of the answer."""
    html_preview = _is_html_preview(opened.name, query)
    content_type = "text/html; charset=utf-8" if html_preview else passive_content_type(opened.name)
    headers = _headers(opened, content_type, download=query.download, html_preview=html_preview)
    etag = headers["ETag"]
    if _already_has(query.if_none_match, etag):
        return fixed_stream(304, b"", content_type, headers)
    try:
        span = byte_range(query.range if query.if_range in (None, etag) else None, opened.size)
    except RangeNotSatisfiableError:
        headers["Content-Range"] = f"bytes */{opened.size}"
        return fixed_stream(416, b"", content_type, headers)
    status, (start, stop) = 200, (0, opened.size)
    if span is not None:
        status, (start, stop) = 206, span
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{opened.size}"
    return FileStream(status, content_type, stop - start, _read(opened, start, stop), headers)
