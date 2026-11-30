from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from agent import state as _state
from agent.runtime.external.harness_render import (
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
)
from agent.runtime.external.harness_render import (
    MAX_INPUT_IMAGE_BYTES as MAX_INPUT_IMAGE_BYTES,
)
from agent.runtime.external.harness_render import (
    fit_input_images as fit_input_images,
)
from agent.runtime.external.harness_render import (
    native_images as native_images,
)
from agent.runtime.external.harness_render import (
    render_message as render_message,
)
from agent.runtime.external.harness_render import (
    render_messages as render_messages,
)
from agent.runtime.external.harness_render import (
    skipped_images_note as skipped_images_note,
)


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
