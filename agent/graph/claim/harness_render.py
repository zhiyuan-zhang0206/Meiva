from __future__ import annotations

from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from agent import state as _state
from agent.preparation.attachments import (
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
)
from agent.preparation.attachments import (
    MAX_INPUT_IMAGE_BYTES as MAX_INPUT_IMAGE_BYTES,
)
from agent.preparation.attachments import (
    fit_input_images as fit_input_images,
)
from agent.preparation.attachments import (
    native_images_from_content,
    render_harness_content,
)
from agent.preparation.attachments import (
    skipped_images_note as skipped_images_note,
)
from base.agents.messages.kwargs import read_meiva_kwargs
from base.lm.content import message_content
from base.lm.harness import ImageBlock


# meiva:note
# Filter out agent replies from a sequence of messages.
# meiva:link agent/graph/docs/harness-turn.md
def pending_messages(
    messages_or_state: _state.AgentState | Sequence[BaseMessage],
) -> list[BaseMessage]:
    messages = (
        messages_or_state.messages
        if isinstance(messages_or_state, _state.AgentState)
        else messages_or_state
    )
    return [message for message in messages if not isinstance(message, (AIMessage, ToolMessage))]


def render_messages(messages: Sequence[BaseMessage], *, inline_images: bool = False) -> str:
    return "\n\n".join(
        render_message(message, inline_images=inline_images) for message in messages
    ).strip()


def render_message(message: BaseMessage, *, inline_images: bool = False) -> str:
    kwargs = read_meiva_kwargs(message)
    return render_harness_content(
        message_content(message),
        uploads=kwargs.get("meiva_image_uploads"),
        body_start=kwargs.get("meiva_inbound_body_start"),
        inline_images=inline_images,
    )


def native_images(messages: Sequence[BaseMessage]) -> tuple[tuple[ImageBlock, ...], int]:
    return native_images_from_content(message_content(message) for message in messages)
