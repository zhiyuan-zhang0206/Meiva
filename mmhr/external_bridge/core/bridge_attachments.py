"""Stage Bridge inbox attachments locally and split inline images from path notices."""

import asyncio
import base64
from dataclasses import dataclass
from pathlib import Path

from base.api_contracts.harness.arp.commands import (
    IMAGE_MIME_TYPES,
    MAX_IMAGE_BYTES,
    MAX_INPUT_IMAGE_BYTES,
    ImageBlock,
)
from base.api_contracts.host.transport.external_bridge import (
    BridgeInboxItem,
    format_staged_attachment_notice,
)
from base.host.boundary.image_probe import verified_image_dimensions

from .bridge_client import BridgeClient


@dataclass(frozen=True, slots=True)
class PreparedImage:
    mime_type: str
    data_base64: str
    display_name: str


@dataclass(frozen=True, slots=True)
class PreparedAttachments:
    inline_images: tuple[PreparedImage, ...]
    notice_text: str | None

    def image_blocks(self) -> tuple[ImageBlock, ...]:
        return tuple(
            ImageBlock(mime_type=image.mime_type, data_base64=image.data_base64)
            for image in self.inline_images
        )


def combine_prompt_and_notice(content: str, notice_text: str | None) -> str:
    if not notice_text:
        return content
    if not content.strip():
        return notice_text
    return f"{content}\n\n{notice_text}"


def _try_inline_image(
    path: Path, *, mime_type: str, display_name: str, remaining_budget: int
) -> tuple[PreparedImage | None, int]:
    raw = path.read_bytes()
    if len(raw) > remaining_budget:
        return None, 0
    if verified_image_dimensions(raw, expected_mime=mime_type) is None:
        return None, 0
    return (
        PreparedImage(
            mime_type=mime_type,
            data_base64=base64.b64encode(raw).decode("ascii"),
            display_name=display_name,
        ),
        len(raw),
    )


async def stage_bridge_attachments(
    bridge: BridgeClient,
    item: BridgeInboxItem,
    *,
    uploads_dir: Path,
    allow_inline_images: bool = True,
) -> PreparedAttachments:
    if not item.attachments:
        return PreparedAttachments(inline_images=(), notice_text=None)
    inline_images: list[PreparedImage] = []
    notice_entries: list[tuple[str, str, str]] = []
    remaining = MAX_INPUT_IMAGE_BYTES
    for info in item.attachments:
        staged = await bridge.read_attachment(item.inbox_id, info.id, uploads_dir=uploads_dir)
        inlined: PreparedImage | None = None
        if (
            allow_inline_images
            and info.content_type in IMAGE_MIME_TYPES
            and info.size <= MAX_IMAGE_BYTES
            and info.size <= remaining
        ):
            inlined, consumed = await asyncio.to_thread(
                _try_inline_image,
                staged.path,
                mime_type=info.content_type,
                display_name=info.name,
                remaining_budget=remaining,
            )
            remaining -= consumed
        if inlined is not None:
            inline_images.append(inlined)
        else:
            notice_entries.append((str(staged.path.resolve()), info.name, info.content_type))
    notice_text = format_staged_attachment_notice(notice_entries) if notice_entries else None
    return PreparedAttachments(inline_images=tuple(inline_images), notice_text=notice_text)
