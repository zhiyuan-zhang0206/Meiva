"""ChatAnthropic subclass that surfaces thinking_tokens in usage_metadata.

langchain-anthropic's `_create_usage_metadata` drops `output_tokens_details`
from the Anthropic SDK `Usage` model — even though the model has
`output_tokens_details.thinking_tokens` (the reasoning token count, present for
every thinking-enabled call). Without it, `usage_metadata.output_token_details`
is always empty for all `ChatAnthropic`-routed models (claude-*, deepseek-*), so
`reasoning` stays 0 in observability.

`ThinkingTokensChatAnthropic` overrides the stream-chunk seam
(`_make_message_chunk_from_anthropic_event`) to capture `thinking_tokens` from
the raw `message_delta` event BEFORE `_create_usage_metadata` drops it, and
supplements the chunk's `usage_metadata.output_token_details.reasoning`.

This is the Anthropic-side mirror of `meiva_harness/lm/compat/openai_reasoning.py`
(`ReasoningContentChatModel` for ChatOpenAI).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import cached_property
from typing import Protocol

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatResult

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_harness.lm.compat.provider_sdks.anthropic_sdk import anthropic
from meiva_harness.lm.compat.provider_sdks.usage_frames import keep_usage_apart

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


# meiva:note
# The part of an Anthropic response `_format_output` reads: its `usage`, whose `speed` the SDK model
# declares only as an extra field.
class _ResponseWithUsage(Protocol):
    @property
    def usage(self) -> object: ...


class ThinkingTokensChatAnthropic(ChatAnthropic):
    """ChatAnthropic that retains `thinking_tokens` in `usage_metadata`.

    Overrides the single chunk-conversion seam so downstream consumers
    (`meiva_harness.agent.llm.usage.log_llm_usage`, `meiva_harness.agent.graph.llm.node._finalize_turn_observability`,
    `meiva_harness.history.timeline`, `gateway.inspect.router`) all see a non-zero
    `reasoning` count — no other file needs to change.
    """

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

    @cached_property
    def _client(self) -> anthropic.Client:
        return keep_usage_apart(super()._client)

    @cached_property
    def _async_client(self) -> anthropic.AsyncClient:
        return keep_usage_apart(super()._async_client)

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

    def _format_output(
        self,
        data: _ResponseWithUsage,
        *,
        generation_info: dict[str, object] | None = None,
        **kwargs: object,
    ) -> ChatResult:
        result = super()._format_output(data, generation_info=generation_info, **kwargs)
        speed = getattr(data.usage, "speed", None)
        if speed is not None:
            for generation in result.generations:
                generation.message.response_metadata["speed"] = speed
        return result

    def _make_message_chunk_from_anthropic_event(
        self,
        event: anthropic.types.RawMessageStreamEvent,
        *,
        stream_usage: bool = True,
        coerce_content_to_string: bool = False,
        block_start_event: anthropic.types.RawMessageStreamEvent | None = None,
    ) -> tuple[AIMessageChunk | None, anthropic.types.RawMessageStreamEvent | None]:
        msg, next_block_start = super()._make_message_chunk_from_anthropic_event(
            event,
            stream_usage=stream_usage,
            coerce_content_to_string=coerce_content_to_string,
            block_start_event=block_start_event,
        )
        return retain_usage_details(msg, event), next_block_start


def retain_usage_details(msg: AIMessageChunk | None, event: object) -> AIMessageChunk | None:
    # meiva:note
    # The chunk the SDK's conversion built is the input here, so a caller (and a
    # test) supplies it directly; this puts back the two details that conversion
    # drops: the service `speed` on a `message_start` event, and
    # `output_tokens_details.thinking_tokens` on a `message_delta` event, which
    # lands as `output_token_details.reasoning`.
    if msg is None:
        return msg
    kind = getattr(event, "type", None)
    # meiva:note
    # Emit once: LangChain concatenates repeated string metadata while
    # combining chunks. The start event carries the actual service speed.
    if kind == "message_start":
        message = getattr(event, "message", None)
        speed = getattr(getattr(message, "usage", None), "speed", None)
        if speed is not None:
            msg.response_metadata["speed"] = speed
    # meiva:note
    # The `message_delta` event carries the final usage including
    # output_tokens_details.thinking_tokens — which the upstream
    # _create_usage_metadata drops. Supplement the chunk's usage_metadata.
    elif kind == "message_delta" and msg.usage_metadata is not None:
        usage = object_of(getattr, event, "usage", None)
        output_details = object_of(getattr, usage, "output_tokens_details", None)
        if output_details is not None:
            reported = object_of(getattr, output_details, "thinking_tokens", 0)
            thinking_tokens = reported if isinstance(reported, int) else 0
            if thinking_tokens > 0:
                existing = msg.usage_metadata.get("output_token_details") or {}
                if "reasoning" not in existing and "reasoning_tokens" not in existing:
                    # meiva:note
                    # Construct a fresh OutputTokenDetails dict (TypedDict,
                    # total=False) so the type checker is satisfied.
                    msg.usage_metadata["output_token_details"] = {
                        **existing,
                        "reasoning": thinking_tokens,
                    }
    return msg
