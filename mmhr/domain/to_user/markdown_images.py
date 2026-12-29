"""Extract and safely probe intrinsic pixel dimensions for Markdown workspace images."""

from __future__ import annotations

import stat
import threading
from collections import OrderedDict
from pathlib import Path

from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelineItemKind,
    TimelineItemV4,
    TimelinePageV4,
)
from base.api_contracts.runtime.events import ImageDimensions
from base.host.boundary.image_probe import image_dimensions

from .host_links import LinkedFilePolicy
from .host_workspace import resolve_host_file_path

_MAX_IMAGES_PER_ITEM = 64
_MAX_CACHE_ENTRIES = 2048
_MAX_DEST_LEN = 2048
_MAX_TITLE_LEN = 2048
_SUPPORTED_IMAGE_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg"}
)


class MarkdownImageCache:
    """Thread-safe bounded LRU cache keyed by `(resolved_path, mtime_ns, size)`."""

    def __init__(self, *, max_entries: int = _MAX_CACHE_ENTRIES) -> None:
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, int, int], tuple[int, int] | None] = OrderedDict()

    def clear(self) -> None:
        """Drop all cached entries."""
        with self._lock:
            self._entries.clear()

    def probe(self, resolved: Path) -> tuple[int, int] | None:
        """Return cached `(width, height)` for regular file `resolved`, probing on miss."""
        try:
            info = resolved.stat()
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        key = (str(resolved), info.st_mtime_ns, info.st_size)
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
        dims = image_dimensions(resolved)
        with self._lock:
            self._entries[key] = dims
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                _ = self._entries.popitem(last=False)
        return dims


def _is_local_image_href(href: str) -> bool:
    trimmed = href.strip()
    if not trimmed or trimmed.startswith(("#", "//")):
        return False
    lower = trimmed.lower()
    if lower.startswith("file://"):
        return True
    # Skip explicit non-file URL schemes (http:, https:, data:, blob:, ...).
    colon = trimmed.find(":")
    if colon > 0:
        scheme = trimmed[:colon]
        if scheme[0].isalpha() and all(ch.isalnum() or ch in "+.-" for ch in scheme[1:]):
            return False
    return True


def _skip_inline_code(text: str, idx: int, unmatched_ticks: set[int]) -> int:
    end = idx
    n = len(text)
    while end < n and text[end] == "`":
        end += 1
    tick_len = end - idx
    if tick_len in unmatched_ticks:
        return end
    close = text.find("`" * tick_len, end)
    # Ensure exact fence run length matches; cache dead lengths for O(N) total work.
    while close != -1:
        after = close + tick_len
        if after >= n or text[after] != "`":
            return after
        while after < n and text[after] == "`":
            after += 1
        close = text.find("`" * tick_len, after)
    unmatched_ticks.add(tick_len)
    return end


def _is_blank_line_break(text: str, idx: int) -> bool:
    if text[idx] != "\n":
        return False
    n = len(text)
    j = idx + 1
    while j < n and text[j] in " \t\r":
        j += 1
    return j < n and text[j] == "\n"


def _match_image_alt_closes(prose: str, unmatched_ticks: set[int]) -> dict[int, int]:
    """Map each `![` opening bracket index to its balanced `]` index in O(N) time."""
    closes: dict[int, int] = {}
    stack: list[int] = []
    i = 0
    n = len(prose)
    while i < n:
        ch = prose[i]
        if ch == "`":
            i = _skip_inline_code(prose, i, unmatched_ticks)
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            stack.append(i)
        elif ch == "]" and stack:
            open_idx = stack.pop()
            if open_idx > 0 and prose[open_idx - 1] == "!":
                closes[open_idx] = i
        elif _is_blank_line_break(prose, i):
            stack.clear()
        i += 1
    return closes


def _skip_optional_title(text: str, idx: int) -> int | None:
    n = len(text)
    i = idx
    if i < n and text[i] in ('"', "'", "("):
        close_ch = ")" if text[i] == "(" else text[i]
        i += 1
        limit = min(n, i + _MAX_TITLE_LEN)
        while i < limit and text[i] != close_ch:
            if _is_blank_line_break(text, i):
                return None
            if text[i] == "\\" and i + 1 < n:
                i += 2
                continue
            i += 1
        if i >= limit or text[i] != close_ch:
            return None
        i += 1
        while i < n and text[i] in " \t\n\r":
            i += 1
    return i


def _skip_ws(text: str, idx: int) -> int:
    n = len(text)
    i = idx
    while i < n and text[i] in " \t\n\r":
        i += 1
    return i


def _parse_angle_destination(text: str, idx: int) -> tuple[str, int] | None:
    n = len(text)
    i = idx + 1
    limit = min(n, i + _MAX_DEST_LEN)
    chars: list[str] = []
    while i < limit and text[i] != ">" and text[i] not in "\n\r":
        if text[i] == "\\" and i + 1 < n:
            chars.append(text[i + 1])
            i += 2
            continue
        chars.append(text[i])
        i += 1
    if i >= limit or text[i] != ">":
        return None
    return "".join(chars), i + 1


def _parse_bare_destination(text: str, idx: int) -> tuple[str, int] | None:
    n = len(text)
    i = idx
    limit = min(n, i + _MAX_DEST_LEN)
    chars: list[str] = []
    paren_depth = 0
    while i < limit:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            chars.append(text[i + 1])
            i += 2
            continue
        if ch in " \t\n\r":
            break
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            if paren_depth == 0:
                break
            paren_depth -= 1
        chars.append(ch)
        i += 1
    if i >= limit and i < n and text[i] not in " \t\n\r)":
        return None
    return "".join(chars), i


def _parse_link_destination(text: str, idx: int) -> tuple[str, int] | None:
    """Parse `(destination "optional title")` starting right after `(`."""
    n = len(text)
    i = _skip_ws(text, idx)
    if i >= n or text[i] == ")":
        return None
    parsed = (
        _parse_angle_destination(text, i) if text[i] == "<" else _parse_bare_destination(text, i)
    )
    if parsed is None:
        return None
    dest, i = parsed
    after_title = _skip_optional_title(text, _skip_ws(text, i))
    if after_title is None or after_title >= n or text[after_title] != ")":
        return None
    return dest.strip(), after_title + 1


def _strip_fenced_code_blocks(markdown: str) -> str:
    lines = markdown.splitlines(keepends=True)
    kept: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in lines:
        stripped = line.lstrip(" ")
        leading_spaces = len(line) - len(stripped)
        if not fence_char:
            if leading_spaces <= 3 and stripped.startswith(("```", "~~~")):
                ch = stripped[0]
                run = 0
                while run < len(stripped) and stripped[run] == ch:
                    run += 1
                if run >= 3:
                    fence_char = ch
                    fence_len = run
                    continue
            kept.append(line)
        elif leading_spaces <= 3 and stripped.startswith(fence_char * fence_len):
            rest = stripped.lstrip(fence_char).strip()
            if not rest:
                fence_char = ""
                fence_len = 0
    return "".join(kept)


def _try_extract_image_at(
    prose: str, idx: int, alt_closes: dict[int, int]
) -> tuple[str, int] | None:
    n = len(prose)
    if prose[idx] != "!" or idx + 1 >= n or prose[idx + 1] != "[":
        return None
    close_idx = alt_closes.get(idx + 1)
    if close_idx is None:
        return None
    after_alt = close_idx + 1
    if after_alt >= n or prose[after_alt] != "(":
        return None
    return _parse_link_destination(prose, after_alt + 1)


def extract_markdown_image_targets(markdown: str) -> tuple[str, ...]:
    """Return unique local Markdown image destinations in order, ignoring code blocks/spans."""
    if "![" not in markdown:
        return ()
    prose = _strip_fenced_code_blocks(markdown)
    if "![" not in prose or ")" not in prose:
        return ()
    unmatched_ticks: set[int] = set()
    alt_closes = _match_image_alt_closes(prose, unmatched_ticks)
    if not alt_closes:
        return ()
    unmatched_ticks.clear()
    found: list[str] = []
    seen: set[str] = set()
    i = 0
    n = len(prose)
    while i < n and len(found) < _MAX_IMAGES_PER_ITEM:
        ch = prose[i]
        if ch == "`":
            i = _skip_inline_code(prose, i, unmatched_ticks)
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        parsed = _try_extract_image_at(prose, i, alt_closes)
        if parsed is None:
            i += 1
            continue
        dest, i = parsed
        if dest and _is_local_image_href(dest) and dest not in seen:
            seen.add(dest)
            found.append(dest)
    return tuple(found)


def _probe_target(
    workspace: Path,
    href: str,
    *,
    policy: LinkedFilePolicy | None,
    cache: MarkdownImageCache | None,
) -> tuple[int, int] | None:
    try:
        candidate = resolve_host_file_path(workspace, href, policy=policy)
        resolved = candidate.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return None
    # When no LinkedFilePolicy is configured, fail closed against escapes outside workspace.
    if policy is None:
        try:
            ws_root = workspace.resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if not resolved.is_relative_to(ws_root):
            return None
    if resolved.suffix.lower() not in _SUPPORTED_IMAGE_EXTS:
        return None
    if cache is not None:
        return cache.probe(resolved)
    try:
        info = resolved.stat()
    except OSError:
        return None
    return image_dimensions(resolved) if stat.S_ISREG(info.st_mode) else None


def probe_markdown_image_dimensions(
    markdown: str,
    *,
    workspace: Path | None,
    policy: LinkedFilePolicy | None = None,
    cache: MarkdownImageCache | None = None,
) -> dict[str, ImageDimensions] | None:
    """Probe dimensions for local Markdown image references in `markdown`."""
    if workspace is None or "![" not in markdown:
        return None
    targets = extract_markdown_image_targets(markdown)
    if not targets:
        return None
    results: dict[str, ImageDimensions] = {}
    for target in targets:
        dims = _probe_target(workspace, target, policy=policy, cache=cache)
        if dims is not None:
            results[target] = ImageDimensions(width=dims[0], height=dims[1])
    return results or None


def enrich_item_markdown_images(
    item: TimelineItemV4,
    *,
    workspace: Path | None,
    policy: LinkedFilePolicy | None = None,
    cache: MarkdownImageCache | None = None,
) -> TimelineItemV4:
    """Attach probed `markdown_image_dimensions` on read/publish without mutating SQLite rows."""
    if (
        workspace is None
        or item.kind is not TimelineItemKind.ASSISTANT_MESSAGE
        or "![" not in item.payload
    ):
        return item
    dims = probe_markdown_image_dimensions(
        item.payload, workspace=workspace, policy=policy, cache=cache
    )
    if not dims:
        return item
    return item.model_copy(
        update={"meta": item.meta.model_copy(update={"markdown_image_dimensions": dims})}
    )


def enrich_page_markdown_images(
    page: TimelinePageV4,
    *,
    workspace: Path | None,
    policy: LinkedFilePolicy | None = None,
    cache: MarkdownImageCache | None = None,
) -> TimelinePageV4:
    """Attach probed `markdown_image_dimensions` for every eligible item in `page`."""
    if workspace is None or not page.items:
        return page
    changed = False
    enriched: list[TimelineItemV4] = []
    for item in page.items:
        updated = enrich_item_markdown_images(item, workspace=workspace, policy=policy, cache=cache)
        if updated is not item:
            changed = True
        enriched.append(updated)
    return page.model_copy(update={"items": tuple(enriched)}) if changed else page
