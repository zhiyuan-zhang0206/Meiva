# meiva:link agent/graph/docs/harness-foreground.md

import base64
from collections.abc import Iterable, Sequence

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.delivery import (
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
)
from base.lm.harness.delivery import (
    MAX_INPUT_IMAGE_BYTES as MAX_INPUT_IMAGE_BYTES,
)
from base.lm.harness.delivery import ImageBlock


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _format_image_uploads_note(raw: object) -> str | None:
    if not is_object_list(raw) or not raw:
        return None
    lines = ["Attached images:"]
    for item in raw:
        if not is_object_dict(item):
            continue
        name = item.get("name")
        content_type = item.get("content_type")
        size = item.get("size")
        target = item.get("path") or item.get("url")
        if (
            isinstance(name, str)
            and isinstance(content_type, str)
            and isinstance(size, int)
            and not isinstance(size, bool)
            and isinstance(target, str)
        ):
            lines.append(f"- {name} ({content_type}, {_format_bytes(size)}): {target}")
    return "\n".join(lines) if len(lines) > 1 else None


def _strip_image_placeholder(text: str, *, body_start: int | None) -> str:
    if isinstance(body_start, int) and 0 <= body_start <= len(text):
        head = text[:body_start]
        body = text[body_start:]
        if body in {"[image]", "[files]"}:
            return head.rstrip()
    if text in {"[image]", "[files]"}:
        return ""
    return text


def _render_content(
    content: str | list[str | dict[str, object]], *, omit_images: bool
) -> tuple[str, int]:
    if isinstance(content, str):
        return content, 0
    parts: list[str] = []
    native_count = 0
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(str(block["text"]))
        elif block.get("type") == "image_url" and omit_images:
            native_count += 1
        else:
            parts.append(f"[{block.get('type', 'attachment')}]")
    return "\n".join(parts), native_count


def render_harness_content(
    content: str | list[str | dict[str, object]],
    *,
    uploads: object,
    body_start: object,
    inline_images: bool = False,
) -> str:
    image_note = _format_image_uploads_note(uploads)
    text, native_count = _render_content(
        content, omit_images=inline_images or image_note is not None
    )
    if image_note is None and native_count == 0:
        return text
    if inline_images and is_object_list(uploads) and native_count == len(uploads):
        image_note = None
    cleaned = _strip_image_placeholder(
        text, body_start=body_start if isinstance(body_start, int) else None
    )
    return "\n\n".join(part for part in (cleaned, image_note) if part)


_DATA_URL = "data:"


def native_images_from_content(
    contents: Iterable[str | list[str | dict[str, object]]],
) -> tuple[tuple[ImageBlock, ...], int]:
    images: list[ImageBlock] = []
    skipped = 0
    for content in contents:
        if isinstance(content, str):
            continue
        for block in content:
            if isinstance(block, str) or block.get("type") != "image_url":
                continue
            image_url = block.get("image_url")
            url = image_url.get("url") if is_object_dict(image_url) else None
            if not isinstance(url, str) or not url.startswith(_DATA_URL):
                raise ValueError("an inlined image block must carry a data URL")
            head, _, data = url.partition(",")
            mime, _, encoding = head[len(_DATA_URL) :].partition(";")
            if encoding != "base64":
                raise ValueError(f"an inlined image must be base64, got {encoding!r}")
            if len(base64.b64decode(data, validate=True)) > MAX_IMAGE_BYTES:
                skipped += 1
                continue
            images.append(ImageBlock(mime_type=mime, data_base64=data))
    return tuple(images), skipped


def fit_input_images(
    rows: Sequence[Sequence[ImageBlock]],
) -> tuple[tuple[tuple[ImageBlock, ...], ...], int]:
    total = 0
    skipped = 0
    kept: list[tuple[ImageBlock, ...]] = []
    for images in rows:
        fits: list[ImageBlock] = []
        for image in images:
            size = len(base64.b64decode(image.data_base64, validate=True))
            if total + size > MAX_INPUT_IMAGE_BYTES:
                skipped += 1
                continue
            total += size
            fits.append(image)
        kept.append(tuple(fits))
    return tuple(kept), skipped


def skipped_images_note(skipped: int) -> str:
    noun = "image was" if skipped == 1 else "images were"
    return (
        f"{skipped} attached {noun} not sent inline because of its size (limit "
        f"{MAX_IMAGE_BYTES // (1024 * 1024)} MB per image, {MAX_INPUT_IMAGE_BYTES // (1024 * 1024)} MB "
        "per input); open the file at the path listed above."
    )
