"""Read SDK call receipts from Meiva Harness messages."""

from collections.abc import Sequence

from base.api_contracts.runtime.events import SdkCall
from meiva_harness.messages.kwargs import MeivaMsgType, read_meiva_kwargs


# meiva:note
# Extracts recorded runtime SDK call tallies per tool_call_id from exec_output ToolMessages in messages[start:].
def sdk_calls_by_tool_call_id(
    messages: Sequence[object], start: int = 0
) -> dict[str, list[SdkCall]]:
    from langchain_core.messages import ToolMessage

    out: dict[str, list[SdkCall]] = {}
    for msg in messages[start:]:
        if not isinstance(msg, ToolMessage):
            continue
        kwargs = read_meiva_kwargs(msg)
        if kwargs.get("meiva_msg_type") != MeivaMsgType.EXEC_OUTPUT:
            continue
        calls = kwargs.get("sdk_calls")
        if calls is None:
            continue
        out[msg.tool_call_id] = [SdkCall.model_validate(entry) for entry in calls]
    return out
