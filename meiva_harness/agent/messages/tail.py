from __future__ import annotations

from langchain_core.messages import AnyMessage, SystemMessage

from meiva_harness.messages.kwargs import MeivaMsgType, read_meiva_kwargs

__all__ = [
    "has_conversation",
]


# meiva:note
# Whether anything beyond the standing head (SystemMessage and context notes)
# has been said in this context window yet.
def has_conversation(messages: list[AnyMessage]) -> bool:
    return any(
        not isinstance(m, SystemMessage)
        and read_meiva_kwargs(m).get("meiva_msg_type") != MeivaMsgType.SYSTEM_NOTE
        for m in messages
    )
