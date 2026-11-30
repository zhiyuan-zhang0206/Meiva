from __future__ import annotations

from langchain_core.messages import AIMessage

from tests.e2e.fakes.scripted_model import ScriptedFakeChatModel, user_facing

_REPLY = AIMessage(
    content=user_facing("I finished this turn."),
    usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
)


def build(model: str, *, agent_id: int | None) -> ScriptedFakeChatModel:
    return ScriptedFakeChatModel(script=(_REPLY, _REPLY))
