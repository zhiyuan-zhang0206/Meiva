"""Recovery for a conversation that fails Anthropic's preserved-thinking prefix check.

claude 5.6 / Fable 5.2 answer 400 when `system`, `tools` or an earlier message changed after a
thinking block was produced (a release that rewords the tool docstring is enough). Requests stay
strict, but that history can never be accepted as it stands, and compaction would resend it too, so
exactly that 400 is resent once with `drop_block`: the API drops the invalid thinking blocks and
answers.

The choice lives in the history and nowhere else. A reply that reports dropped blocks is marked;
later requests over a history holding the mark send `drop_block` from the start; compaction removes
the mark together with the invalid blocks, and the conversation is strict again. The llm node reads
the same mark to tell the agent and the timeline, once per history.

https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/fix-bound-to-a-different-conversation
"""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from typing import Protocol, TypeGuard

from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatResult

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.log import logger
from meiva_harness.lm.compat.anthropic_thinking import HistorySafeChatAnthropic, ImageDownscaler
from meiva_harness.lm.compat.provider_sdks.anthropic_sdk import anthropic
from meiva_harness.lm.reasoning import DROPPED_THINKING_KEY, dropped_thinking_model

_BINDING_BETA = "thinking-binding-controls-2026-08-01"
# meiva:note
# The only part of the error Anthropic says to match on: every 400 shares the type
# `invalid_request_error`, and the rest of the sentence may be reworded.
_MISMATCH_ERROR = "The block is bound to a different conversation"


def _history_needs_drop_block(messages: Sequence[BaseMessage], model: str) -> bool:
    # meiva:note
    # Another model's mark is ignored: not every claude model is known to accept the field, and a
    # model that needs it gets there through the 400.
    return any(dropped_thinking_model(message) == model for message in messages)


def _mark_dropped_blocks(
    response_metadata: dict[str, object], input_transformations: object, *, model: str
) -> None:
    if not is_object_list(input_transformations):
        return
    if any(
        getattr(entry, "type", None) == "thinking_dropped"
        and getattr(entry, "reason", None) == "prefix_binding_mismatch"
        for entry in input_transformations
    ):
        response_metadata[DROPPED_THINKING_KEY] = model


def _accepts_drop_block(payload: dict[str, object]) -> bool:
    # meiva:note
    # The API refuses the setting on a request with thinking off.
    thinking = payload.get("thinking")
    return not is_object_dict(thinking) or thinking.get("type") not in ("disabled", "between_tools")


def _with_drop_block(payload: dict[str, object]) -> dict[str, object]:
    thinking = payload.get("thinking")
    betas = payload.get("betas")
    return {
        **payload,
        "thinking": {
            **(thinking if is_object_dict(thinking) else {"type": "adaptive"}),
            "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        },
        "betas": [*(betas if is_object_list(betas) else []), _BINDING_BETA],
    }


def _recovery_payload(
    payload: dict[str, object], error: anthropic.BadRequestError
) -> dict[str, object]:
    """What to resend after `error`; re-raises every 400 that dropping blocks cannot fix."""
    if _MISMATCH_ERROR not in error.message or not _accepts_drop_block(payload):
        raise error
    logger.warning(
        "[thinking-prefix] {model} refused the history because its prefix changed; resending with "
        "drop_block, which drops the invalid thinking. Find what changed: {error}",
        model=payload.get("model"),
        error=error.message,
        event="thinking_prefix_mismatch",
    )
    return _with_drop_block(payload)


class _Create(Protocol):
    def __call__(self, payload: dict[str, object]) -> object: ...


class _ACreate(Protocol):
    def __call__(self, payload: dict[str, object]) -> Awaitable[object]: ...


def _is_create(fn: object) -> TypeGuard[_Create]:
    return callable(fn)


def _is_acreate(fn: object) -> TypeGuard[_ACreate]:
    return callable(fn)


class PrefixRecoveringChatAnthropic(HistorySafeChatAnthropic):
    """The claude chat model: a history whose prefix changed loses its old thinking, not its life."""

    # meiva:note
    # Restated because type checkers synthesize a pydantic subclass's signature from its fields.
    def __init__(
        self,
        *args: object,
        image_downscaler: ImageDownscaler | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(*args, image_downscaler=image_downscaler, **kwargs)

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        messages = self._convert_input(input_).to_messages()
        payload = super()._get_request_payload(messages, stop=stop, **kwargs)
        if _history_needs_drop_block(messages, self.model) and _accepts_drop_block(payload):
            return _with_drop_block(payload)
        return payload

    # meiva:note
    # Every sync, async, streamed and whole-reply call goes through one of these two.
    def _create(self, payload: dict[str, object]) -> object:
        create = object_of(getattr, super(), "_create")
        if not _is_create(create):
            raise TypeError("super()._create is not callable")
        try:
            return create(payload)
        except anthropic.BadRequestError as error:
            return create(_recovery_payload(payload, error))

    async def _acreate(self, payload: dict[str, object]) -> object:
        acreate = object_of(getattr, super(), "_acreate")
        if not _is_acreate(acreate):
            raise TypeError("super()._acreate is not callable")
        try:
            return await acreate(payload)
        except anthropic.BadRequestError as error:
            return await acreate(_recovery_payload(payload, error))

    # meiva:note
    # A whole reply carries the dropped blocks on the response; a streamed one on `message_start`.
    def _format_output(
        self,
        data: object,
        **kwargs: object,
    ) -> ChatResult:
        result = super()._format_output(data, **kwargs)  # pyright: ignore[reportArgumentType]
        for generation in result.generations:
            _mark_dropped_blocks(
                generation.message.response_metadata,
                getattr(data, "input_transformations", None),
                model=self.model,
            )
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
        if msg is not None and event.type == "message_start":
            _mark_dropped_blocks(
                msg.response_metadata,
                getattr(event.message, "input_transformations", None),
                model=self.model,
            )
        return msg, next_block_start
