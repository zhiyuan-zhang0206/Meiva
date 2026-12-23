# meiva:note
# Reading the SDK-call tally back off exec_output messages.

from __future__ import annotations

from langchain_core.messages import HumanMessage, ToolMessage

from base.api_contracts.runtime_event import SdkCall
from meiva_harness.history.sdk_calls import sdk_calls_by_tool_call_id


def _exec_output(tool_call_id: str, sdk_calls: list[dict[str, object]] | None) -> ToolMessage:
    kwargs: dict[str, object] = {"meiva_msg_type": "exec_output"}
    if sdk_calls is not None:
        kwargs["sdk_calls"] = sdk_calls
    return ToolMessage(content="out", tool_call_id=tool_call_id, additional_kwargs=kwargs)


def test_sdk_calls_by_tool_call_id_reads_exec_output_metadata() -> None:
    """Present-and-empty maps to `[]` (a real zero); a message without the field
    stays absent from the map; other messages are ignored."""
    messages = [
        HumanMessage(content="hi"),
        _exec_output("tc-1", [{"method": "files.read", "count": 3}]),
        _exec_output("tc-2", []),
        _exec_output("tc-3", None),
        ToolMessage(content="x", tool_call_id="tc-4"),
    ]
    assert sdk_calls_by_tool_call_id(messages) == {
        "tc-1": [SdkCall(method="files.read", count=3)],
        "tc-2": [],
    }


def test_sdk_calls_by_tool_call_id_respects_the_start_window() -> None:
    """Only messages[start:] is scanned — the rendered span."""
    messages = [
        _exec_output("tc-1", [{"method": "files.read", "count": 1}]),
        _exec_output("tc-2", [{"method": "shell.run", "count": 1}]),
    ]
    assert set(sdk_calls_by_tool_call_id(messages, start=1)) == {"tc-2"}
