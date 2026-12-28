"""An HTTP answer that sends one host file in pieces, with `Range` support."""

import asyncio
import re
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from urllib.parse import quote

from .host_workspace import FileMediaQuery, OpenedFile, file_version, passive_content_type

# How much of a file is held in memory at a time, per viewer.
CHUNK_BYTES = 256 << 10
_ENTITY_TAG = re.compile(r'(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")')
# No file is so large that a position needs more digits, and `int` refuses several thousand.
_RANGE = re.compile(r"bytes=\s*([0-9]{0,19})-([0-9]{0,19})\s*")
SITE_ENTRY_HEADER = "X-Meiva-Site-Entry"
SITE_ROOT_HEADER = "X-Meiva-Site-Root"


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
    match = _RANGE.fullmatch(header)
    if match is None:
        return None
    first, last = match[1], match[2]
    return (int(first) if first else None), (int(last) if last else None)


def byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """The `[start, stop)` a single-range `Range` header asks for, or None for the whole file.

    A header that is not served here (another unit, several ranges, bad syntax, a number beyond any
    file) is ignored, as HTTP allows.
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


def file_stream(opened: OpenedFile, query: FileMediaQuery) -> FileStream:
    """Answer from an open file; only passive bytes are ever inline on the media route."""
    if query.site_root == "":
        # Binding needs only the entry and directory, even over a slow peer.
        if opened.site_root is None:
            raise ValueError("Missing preview directory")
        headers = {
            SITE_ENTRY_HEADER: quote(opened.path),
            SITE_ROOT_HEADER: quote(str(opened.site_root)),
        }
        return fixed_stream(200, b"", "application/octet-stream", headers)
    content_type = passive_content_type(opened.name)
    save = query.download or content_type == "application/octet-stream"
    disposition = "attachment" if save else "inline"
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-cache",
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(opened.name, safe='')}",
        "Cross-Origin-Resource-Policy": "same-origin",
        "ETag": f'"{opened.version}"',
        "X-Content-Type-Options": "nosniff",
    }
    return condition_stream(
        query, content_type, headers, opened.size, lambda start, stop: _read(opened, start, stop)
    )


def condition_stream(
    query: FileMediaQuery,
    content_type: str,
    headers: dict[str, str],
    total_size: int,
    read: Callable[[int, int], AsyncIterator[bytes]],
) -> FileStream:
    """Apply validators and ranges to the representation the browser actually sees."""
    etag = headers["ETag"]
    if _already_has(query.if_none_match, etag):
        return fixed_stream(304, b"", content_type, headers)
    try:
        span = byte_range(query.range if query.if_range in (None, etag) else None, total_size)
    except RangeNotSatisfiableError:
        headers["Content-Range"] = f"bytes */{total_size}"
        return fixed_stream(416, b"", content_type, headers)
    status, (start, stop) = 200, (0, total_size)
    if span is not None:
        status, (start, stop) = 206, span
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{total_size}"
    return FileStream(status, content_type, stop - start, read(start, stop), headers)
