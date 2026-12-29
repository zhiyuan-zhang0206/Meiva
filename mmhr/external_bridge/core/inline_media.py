"""Read, verify, and SSE-budget inline user-message images for External Bridges."""

from __future__ import annotations

import base64
import binascii
import logging
import os
import stat as stat_mod
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, Literal

from base.api_contracts.runtime.events import ImageDimensions
from base.host.boundary.image_probe import verified_image_dimensions

_log = logging.getLogger(__name__)
ALLOWED_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
MAX_SOURCE_IMAGE_BYTES = 16 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
# Keep inline user-image data URIs well below the browser SSE MAX_FRAME_BYTES (256 KiB).
MAX_SSE_IMAGE_B64_BYTES = 220 * 1024
MAX_INLINE_MESSAGE_BYTES = 160 * 1024
MIN_INLINE_IMAGE_BYTES = 16 * 1024
_WEBP_QUALITIES = (82, 72, 60, 48)
_MAX_EDGES = (None, 1600, 1280, 960, 640)
_SUFFIX_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def inline_image_budgets(entry_count: int, *, text_bytes: int) -> tuple[int, int]:
    """Return `(max_raw_bytes, per_image_budget)` for one user message."""
    max_raw = min(MAX_INLINE_MESSAGE_BYTES, max(0, (MAX_SSE_IMAGE_B64_BYTES - text_bytes) * 3 // 4))
    per_image = max(MIN_INLINE_IMAGE_BYTES, max_raw // entry_count)
    return max_raw, per_image


def _read_bounded(stream: BinaryIO, max_bytes: int) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    limit = max_bytes + 1
    while total < limit:
        chunk = stream.read(min(_READ_CHUNK_BYTES, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            return None
    return b"".join(chunks) if total > 0 else None


def read_media_file(path: Path, *, media_root: Path | None) -> bytes | None:
    if not path.is_absolute():
        return None
    if media_root is not None:
        resolved = path.resolve(strict=True)
        root = media_root.resolve(strict=True)
        if not resolved.is_relative_to(root):
            _log.debug("Ignoring Bridge media outside allowed directory: %s", path.name)
            return None
        target = resolved
    else:
        target = path
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat_mod.S_ISREG(info.st_mode) or info.st_size <= 0:
            return None
        if info.st_size > MAX_SOURCE_IMAGE_BYTES:
            _log.debug("Skipping oversized Bridge media file: %s (%d B)", path.name, info.st_size)
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            return _read_bounded(stream, MAX_SOURCE_IMAGE_BYTES)
    finally:
        if fd >= 0:
            os.close(fd)


def _fit_inline_webp(raw: bytes, *, max_bytes: int) -> tuple[bytes, tuple[int, int]] | None:
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(BytesIO(raw)) as opened:
            image = ImageOps.exif_transpose(opened)
            has_alpha = image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info
            )
            converted = image.convert("RGBA" if has_alpha else "RGB")
    except (Image.DecompressionBombError, OSError, UnidentifiedImageError, ValueError):
        return None
    for edge in _MAX_EDGES:
        if edge is not None and max(converted.size) > edge:
            candidate = converted.copy()
            candidate.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        else:
            candidate = converted
        for quality in _WEBP_QUALITIES:
            buf = BytesIO()
            candidate.save(buf, format="WEBP", quality=quality, method=4)
            encoded = buf.getvalue()
            if len(encoded) <= max_bytes:
                return encoded, candidate.size
    return None


def inline_image_entry(
    raw: bytes,
    mime_type: str,
    *,
    per_image_budget: int,
    remaining_budget: int,
) -> tuple[str, ImageDimensions, int] | None:
    dims = verified_image_dimensions(raw, expected_mime=mime_type)
    if dims is None:
        return None
    limit = min(per_image_budget, remaining_budget)
    if limit <= 0:
        return None
    if len(raw) <= limit:
        data_uri = f"data:{mime_type};base64,{base64.b64encode(raw).decode('ascii')}"
        return data_uri, ImageDimensions(width=dims[0], height=dims[1]), len(raw)
    fitted = _fit_inline_webp(raw, max_bytes=limit)
    if fitted is None:
        return None
    encoded, out_dims = fitted
    data_uri = f"data:image/webp;base64,{base64.b64encode(encoded).decode('ascii')}"
    return data_uri, ImageDimensions(width=out_dims[0], height=out_dims[1]), len(encoded)


def pack_inline_data_uri(
    uri: str,
    *,
    per_image_budget: int,
    remaining_budget: int,
) -> tuple[str, ImageDimensions, int] | None:
    if not uri.startswith("data:") or ";base64," not in uri:
        return None
    header, encoded = uri.split(";base64,", 1)
    mime_type = header.removeprefix("data:").strip().lower()
    if mime_type not in ALLOWED_IMAGE_MIMES:
        return None
    # Rough pre-check before allocating decoded bytes.
    if len(encoded) > (MAX_SOURCE_IMAGE_BYTES * 4 // 3) + 16:
        return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw or len(raw) > MAX_SOURCE_IMAGE_BYTES:
        return None
    return inline_image_entry(
        raw, mime_type, per_image_budget=per_image_budget, remaining_budget=remaining_budget
    )


def pack_inline_refs(
    refs: Sequence[tuple[Literal["url", "local_path"], str]],
    *,
    text_bytes: int,
    media_root: Path | None = None,
) -> tuple[list[str] | None, list[ImageDimensions | None] | None]:
    if not refs:
        return None, None
    max_raw, per_image = inline_image_budgets(len(refs), text_bytes=text_bytes)
    images: list[str] = []
    dimensions: list[ImageDimensions | None] = []
    used = 0
    for kind, value in refs:
        remaining = max_raw - used
        packed: tuple[str, ImageDimensions, int] | None = None
        if kind == "url":
            packed = pack_inline_data_uri(
                value, per_image_budget=per_image, remaining_budget=remaining
            )
        else:
            path = Path(value)
            mime = _SUFFIX_MIMES.get(path.suffix.lower())
            if mime is not None:
                try:
                    raw = read_media_file(path, media_root=media_root)
                except (OSError, ValueError, RuntimeError):
                    raw = None
                if raw is not None:
                    packed = inline_image_entry(
                        raw, mime, per_image_budget=per_image, remaining_budget=remaining
                    )
        if packed is None:
            continue
        uri, dims, byte_count = packed
        images.append(uri)
        dimensions.append(dims)
        used += byte_count
    return (images, dimensions) if images else (None, None)
