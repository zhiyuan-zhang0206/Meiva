"""Build the HumanMessage for a kind='chat' inbound row.

Split out of `claim/node.py` so the multimodal image-inlining path lives in one
focused place: text inbounds envelope-wrap into a string message; multimodal
inbounds wrap the text part into a leading block and inline each referenced
image upload as a native base64 block the model decodes.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from uuid import UUID

from langchain_core.messages import HumanMessage

from base.agents.messages.image_dimensions import (
    image_dimensions_from_bytes,
)
from base.agents.messages.inbound import ClaimedInbound, payload_browser_send_id
from base.agents.messages.inbound_images import (
    StoredUploadFile,
    inbound_image_uploads,
    inbound_upload_files,
)
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.compose import inbox_text
from base.api_contracts.conversation.inbox.quote import payload_quote, quoted_context
from base.log import logger

from .message import InboundTimes, inbound_message


# meiva:note
# A delivered image is read from the copy in the agent's own workspace; one that is gone (deleted
# between send and claim) degrades to a text notice rather than failing the claim.
def _read_image_upload_bytes(img: StoredUploadFile) -> bytes | None:
    if img.path:
        local_path = Path(img.path)
        if local_path.is_file():
            return local_path.read_bytes()
    logger.warning("claim: delivered image upload {!r} unavailable", img.name)
    return None


def _attach_upload_files(
    message: HumanMessage, agent_id: UUID, payload: Mapping[str, object] | None
) -> None:
    upload_files = inbound_upload_files(agent_id, payload)
    if upload_files:
        message.additional_kwargs["meiva_upload_files"] = [
            file.model_dump(exclude_none=True) for file in upload_files
        ]


def _attach_image_dimensions(
    message: HumanMessage, image_dimensions: list[dict[str, int] | None]
) -> None:
    if any(entry is not None for entry in image_dimensions):
        message.additional_kwargs["meiva_image_dimensions"] = image_dimensions


def _build_chat_inbound_with_uploads(
    item: ClaimedInbound,
    image_uploads: tuple[StoredUploadFile, ...],
    body: str,
    body_start: int,
    *,
    picked_up_at: datetime,
) -> HumanMessage:
    content: list[dict[str, object]] = [{"type": "text", "text": body}]
    image_urls: list[str] = []
    image_dimensions: list[dict[str, int] | None] = []
    for img in image_uploads:
        image_urls.append(img.url(item.agent_id))
        raw_bytes = _read_image_upload_bytes(img)
        dims: tuple[int, int] | None = (
            (img.width, img.height)
            if img.width is not None and img.height is not None
            else (image_dimensions_from_bytes(raw_bytes) if raw_bytes is not None else None)
        )
        image_dimensions.append({"width": dims[0], "height": dims[1]} if dims is not None else None)
        if raw_bytes is None:
            content.append({"type": "text", "text": f"[image {img.name} unavailable]"})
        else:
            b64 = base64.standard_b64encode(raw_bytes).decode("ascii")
            content.append(
                {"type": "image_url", "image_url": {"url": f"data:{img.content_type};base64,{b64}"}}
            )
    message = inbound_message(
        content=content,
        source=item.source,
        inbound_id=item.id,
        body_start=body_start,
        times=InboundTimes(arrived_at=item.created_at, picked_up_at=picked_up_at),
        image_urls=image_urls,
    )
    _attach_image_dimensions(message, image_dimensions)
    message.additional_kwargs["meiva_image_uploads"] = [
        {
            "name": img.name,
            "size": img.size,
            "content_type": img.content_type,
            "url": img.url(item.agent_id),
            "path": img.path,
        }
        for img in image_uploads
    ]
    return message


def _build_chat_inbound(
    item: ClaimedInbound,
    *,
    picked_up_at: datetime,
    envelope_inputs: TimestampPolicy,
    expand_command: Callable[[str], str],
) -> HumanMessage:
    raw = expand_command(item.content)
    content, offset = inbox_text(
        raw,
        item.source,
        inputs=envelope_inputs,
        created_at=item.created_at,
        peer=item.peer,
        attachment=item.attachment_notice,
    )
    image_uploads = inbound_image_uploads(item.payload)
    if image_uploads:
        message = _build_chat_inbound_with_uploads(
            item,
            image_uploads,
            content,
            offset,
            picked_up_at=picked_up_at,
        )
    else:
        message = inbound_message(
            content=content,
            source=item.source,
            inbound_id=item.id,
            body_start=offset,
            times=InboundTimes(arrived_at=item.created_at, picked_up_at=picked_up_at),
        )
    _attach_upload_files(message, item.agent_id, item.payload)
    return message


def build_chat_inbound(
    item: ClaimedInbound,
    *,
    picked_up_at: datetime,
    envelope_inputs: TimestampPolicy,
    expand_command: Callable[[str], str],
) -> HumanMessage:
    # meiva:note
    # Render quote context after command expansion so quoted commands stay inert.
    quote = payload_quote(item.payload)
    message = _build_chat_inbound(
        item,
        picked_up_at=picked_up_at,
        envelope_inputs=envelope_inputs,
        expand_command=lambda text: quoted_context(expand_command(text), quote),
    )
    send_id = payload_browser_send_id(item.payload)
    if send_id is not None:
        message.additional_kwargs["meiva_browser_send_id"] = send_id
    if quote is not None:
        message.additional_kwargs["meiva_quote"] = quote.model_dump()
        message.additional_kwargs["meiva_quote_body"] = item.content
    return message
