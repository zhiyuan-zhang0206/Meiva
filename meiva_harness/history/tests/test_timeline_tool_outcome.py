import pytest
from langchain_core.messages import AIMessage, ToolMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock.tests.fakes import system_clock
from meiva_harness.history.timeline import build_timeline_items
from meiva_harness.messages.kwargs import ExecStatus, MeivaMsgType

_INPUTS = TimestampPolicy.from_clock(system_clock(), timestamps_enabled=False)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (ExecStatus.COMPLETED, False),
        (ExecStatus.HALTED, False),
        (ExecStatus.FAILED, True),
        (ExecStatus.TIMED_OUT, True),
        (ExecStatus.CANCELLED, True),
        (ExecStatus.NOT_RUN, None),
        (ExecStatus.UNKNOWN, None),
        (None, None),
    ],
)
def test_an_exec_output_carries_whether_the_run_failed(
    status: ExecStatus | None, expected: bool | None
) -> None:
    kwargs: dict[str, object] = {"meiva_msg_type": MeivaMsgType.EXEC_OUTPUT.value}
    if status is not None:
        kwargs["meiva_exec_status"] = status.value

    items, _ = build_timeline_items(
        [
            AIMessage(
                content="", tool_calls=[{"name": "execute_code", "args": {"code": "1"}, "id": "c1"}]
            ),
            ToolMessage(content="out", tool_call_id="c1", additional_kwargs=kwargs),
        ],
        inputs=_INPUTS,
    )

    assert [item.tool_is_error for item in items if item.kind == "tool_call_output"] == [expected]
