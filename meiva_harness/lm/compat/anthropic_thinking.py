"""ChatAnthropic for every model on the Anthropic protocol (claude-*, deepseek-*).

A claude model refuses thinking blocks another provider signed and images over its size limit;
both are fixed in the outgoing request, never in the stored history.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from copy import copy
from typing import Self

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage

from base.host.boundary.json_values import is_object_dict
from meiva_harness.lm.compat.provider_sdks.billed_chat import BilledChat
from meiva_harness.lm.compat.provider_sdks.usage_frames import UsageReport, anthropic_client_for

type ImageDownscaler = Callable[[str, int], str]

# meiva:note
# Long-edge ceiling for every image sent to a claude-* model, however many the request holds.
# Anthropic rejects larger images once a request holds many of them, and no claude model reads
# more than 2576 px on the long edge, so the ceiling costs the model nothing. It must not depend
# on the rest of the request: claude 5.6 / Fable 5.2 answer 400 when an earlier message changes
# after a thinking block was produced, so a later image may never rewrite an earlier one.
# meiva:link meiva_harness/lm/compat/README.md
_MAX_IMAGE_PX = 3000


# meiva:note
# Anthropic signatures are base64-encoded protobuf tokens without hyphens (>= 50 chars).
# DeepSeek and synthetic fixtures produce UUID4 strings (with hyphens) or short tokens.
def is_foreign_thinking_signature(signature: object) -> bool:
    if not isinstance(signature, str):
        return True
    return "-" in signature or len(signature) < 50


# meiva:note
# Redacted thinking tokens from non-Anthropic providers also carry foreign placeholders.
def _is_foreign_redacted_data(data: object) -> bool:
    if not isinstance(data, str):
        return True
    return "-" in data or len(data) < 50


# meiva:note
# Strip foreign thinking blocks from an AIMessage, replacing with an empty text block if empty.
def _sanitize_ai_content(content: Sequence[object]) -> list[object]:
    new_content: list[object] = []
    for block in content:
        if is_object_dict(block):
            b_type = block.get("type")
            if b_type == "thinking" and is_foreign_thinking_signature(block.get("signature")):
                continue
            if b_type == "redacted_thinking" and _is_foreign_redacted_data(block.get("data")):
                continue
        new_content.append(block)
    if not new_content:
        return [{"type": "text", "text": ""}]
    return new_content


# meiva:note
# Downscale image_url blocks exceeding _MAX_IMAGE_PX via the injected downscaler.
def _downscale_images_in_content(
    content: Sequence[object],
    image_downscaler: ImageDownscaler,
) -> tuple[list[object], bool]:
    changed = False
    new_blocks: list[object] = []
    for block in content:
        if is_object_dict(block) and block.get("type") == "image_url":
            img_obj = block.get("image_url")
            if is_object_dict(img_obj):
                url_val = img_obj.get("url")
                if isinstance(url_val, str):
                    new_url = image_downscaler(url_val, _MAX_IMAGE_PX)
                    if new_url != url_val:
                        new_img_dict: dict[str, object] = dict(img_obj)
                        new_img_dict["url"] = new_url
                        new_block: dict[str, object] = dict(block)
                        new_block["image_url"] = new_img_dict
                        new_blocks.append(new_block)
                        changed = True
                        continue
        new_blocks.append(block)
    return new_blocks, changed


# meiva:note
# Sanitize message history for Anthropic Claude: strip foreign thinking blocks and downscale images.
# Each output message is a function of its input message alone, so appending to a history never
# changes the bytes already sent.
def sanitize_anthropic_messages(
    messages: Sequence[BaseMessage],
    *,
    image_downscaler: ImageDownscaler | None = None,
) -> list[BaseMessage]:
    sanitized: list[BaseMessage] = []
    changed_any = False

    for msg in messages:
        content = msg.content
        msg_changed = False
        if isinstance(msg, AIMessage) and isinstance(content, list):
            new_content = _sanitize_ai_content(content)
            if new_content != content:
                content = new_content
                msg_changed = True

        if image_downscaler is not None and isinstance(content, list):
            content, images_changed = _downscale_images_in_content(content, image_downscaler)
            msg_changed = msg_changed or images_changed

        if msg_changed:
            changed_any = True
            sanitized.append(msg.model_copy(update={"content": content}))
        else:
            sanitized.append(msg)

    return sanitized if changed_any else list(messages)


class HistorySafeChatAnthropic(BilledChat, ChatAnthropic):
    """ChatAnthropic that sends a claude model only history it accepts."""

    def __init__(
        self,
        *args: object,
        image_downscaler: ImageDownscaler | None = None,
        **kwargs: object,
    ) -> None:
        # meiva:note
        # Retain the image downscaler before passing arguments to ChatAnthropic.__init__.
        super().__init__(*args, **kwargs)
        self._image_downscaler = image_downscaler

    def _reporting_to(self, report: UsageReport) -> Self:
        call = copy(self)
        # meiva:note
        # Both are cached properties: a value set on the instance stands for the computed one.
        call._client = anthropic_client_for(self._client, report)
        call._async_client = anthropic_client_for(self._async_client, report)
        return call

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        # meiva:note
        # Strip foreign thinking signatures and resize oversized images before Anthropic payload formatting.
        if self.model.startswith("claude-"):
            messages = self._convert_input(input_).to_messages()
            input_ = sanitize_anthropic_messages(
                messages,
                image_downscaler=self._image_downscaler,
            )
        return super()._get_request_payload(input_, stop=stop, **kwargs)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
