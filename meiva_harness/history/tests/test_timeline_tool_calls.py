import pytest
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime.events import SdkCall
from meiva_harness.history.timeline import build_timeline_items
from meiva_harness.messages.kwargs import MeivaMsgType


def _call_item(name: str, args: dict[str, object], *results: BaseMessage) -> TimelineItem:
    call = AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "c1"}])
    items, _ = build_timeline_items([call, *results], inputs=TimestampPolicy.off())
    (item,) = [item for item in items if item.kind == "tool_call"]
    return item


def _result(sdk_calls: list[dict[str, object]]) -> ToolMessage:
    kwargs: dict[str, object] = {
        "meiva_msg_type": MeivaMsgType.EXEC_OUTPUT.value,
        "sdk_calls": sdk_calls,
    }
    return ToolMessage(content="out", tool_call_id="c1", additional_kwargs=kwargs)


@pytest.mark.parametrize(
    "calls",
    [
        [],
        [("files.read", 3)],
        [("files.read", 3), ("agents.spawn", 1)],
    ],
)
def test_a_code_block_is_named_by_all_its_sdk_calls_and_by_no_source(
    calls: list[tuple[str, int]],
) -> None:
    code = "# files.read\nprint(1)"
    item = _call_item(
        "execute_code",
        {"code": code},
        _result([{"method": method, "count": count} for method, count in calls]),
    )

    assert item.source is None
    assert item.sdk_calls == [SdkCall(method=method, count=count) for method, count in calls]
    assert item.payload == code


def test_a_running_code_block_has_neither_source_nor_sdk_calls() -> None:
    item = _call_item("execute_code", {"code": "print(1)"})

    assert (item.source, item.sdk_calls, item.payload) == (None, None, "print(1)")


def test_a_call_of_an_unknown_tool_keeps_the_name_the_model_gave_it() -> None:
    item = _call_item("read_file", {"path": "a.txt"})

    assert (item.source, item.payload) == ("read_file", "")
