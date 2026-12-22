# pyright: reportOptionalSubscript=false
# Command.update is dict | None; tests always have an update field, narrowing is too verbose
# meiva:note
# Cancel and timeout paths of the exec node. Under the cycling topology a cancel goes to
# after_exec with halted=True, and claim then waits for the next inbound: the agent stands by.
# The durable interrupt case runs the real watcher against a scripted Meiva Harness stop; every other
# case runs a turn without an admitted Meiva Harness turn, whose exec is uninterruptible,
# and scripts the child's outcome. Which outcome halts, what the envelope says and what is
# written back is `plan_dispatch`'s decision, tested without a node in `test_exec_plans.py`.

import asyncio
import threading
from dataclasses import replace
from typing import cast

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime
from langgraph.types import Command

from base.host.env.tests.configuration import defaults, fixture_slices
from base.log.tests.log_records import LogRecords
from base.native_process.runtime_incarnation import StopKind
from meiva.support.turn_resources import HostedTurnResources
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources
from meiva_harness.agent.execution.protocol import ResultPayload
from meiva_harness.agent.graph.exec._result import ExecCompacted, ExecLifecycleKind
from meiva_harness.agent.graph.exec.node import (
    ExecCancelled,
    ExecCrashed,
    ExecDone,
    ExecGoto,
    ExecLifecycle,
    ExecResult,
    ExecTimedOut,
    exec_node,
    exec_node_impl,
)
from meiva_harness.agent.graph.exec.tests.cancel_fixture import ai_with_code
from meiva_harness.agent.graph.exec.tests.process_inputs import (
    ProcessCall,
    ScriptedExecProcess,
    exec_runtime,
)
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_stops import ScriptedStops
from meiva_harness.agent.state import AgentState, ContextReset

_CONFIG: RunnableConfig = {"configurable": {"thread_id": "7"}}


# meiva:note
# A terminate (user or system source) cancels the run with its attribution; a restart the stop
# authority hands over ends the run, says so, and marks the turn unfinished so the claim that takes
# it resumes the turn instead of idling the agent.
@pytest.mark.parametrize(
    ("kind", "source", "marker", "unfinished"),
    [
        ("restart", "user", "[interrupted by restart]", True),
    ],
)
async def test_exec_node_preserves_durable_interrupt_attribution(
    hosted_resources: HostedTurnResources,
    kind: StopKind,
    source: str,
    marker: str,
    unfinished: bool,
) -> None:
    """The real watcher aborts once, preserves partial output, and leaves claim its command."""
    stops = ScriptedStops(1)
    stops.queue(kind, source=source)

    class InterruptedProcess(ScriptedExecProcess):
        async def answer(
            self, call: ProcessCall, outcome: tuple[ExecResult, ResultPayload | None]
        ) -> tuple[ExecResult, ResultPayload | None]:
            await asyncio.wait_for(call.cancel_event.wait(), timeout=5)
            return outcome

    process = InterruptedProcess(
        [(ExecCancelled(output="external side effect already happened\n"), None)]
    )

    result = await exec_node(
        AgentState(messages=[ai_with_code("pass")], halted=False),
        exec_runtime(hosted_resources=stops.bind(hosted_resources)),
        {"configurable": {"thread_id": "1"}},
        process=process,
    )
    assert result.goto == "claim"
    assert result.update["halted"] is True
    message = cast(ToolMessage, result.update["messages"][0])
    assert marker in message.content
    assert cast(dict[str, object], result.update).get("interrupted_by_restart", False) is unfinished
    assert (kind == "restart") == ("cancelled by" not in message.content)
    assert "external side effect already happened" in message.content
    assert stops.meiva_harness_turn.active_stop is None


def _tool_content(command: Command[ExecGoto]) -> str:
    update = cast(dict[str, list[ToolMessage]], command.update)
    return str(update["messages"][0].content)


async def test_exec_node_cancel_event_returns_cancelled_command() -> None:
    process = ScriptedExecProcess([(ExecCancelled(output="partial work\n"), None)])
    state = AgentState(messages=[ai_with_code('print("x")')], halted=False)
    runtime = exec_runtime()

    result = await exec_node(state, runtime, _CONFIG, process=process)

    assert result.goto == "claim"
    content = _tool_content(result)
    assert "Code execution output" in content
    assert "[cancelled by user]" in content
    assert "partial work" in content
    assert cast(dict[str, object], result.update)["halted"] is True


async def test_exec_node_completes_normally_when_nothing_cancels() -> None:
    process = ScriptedExecProcess([(ExecDone(output="hello\n"), None)])
    state = AgentState(messages=[ai_with_code('print("hello")')], halted=False)

    result = await exec_node(state, exec_runtime(), _CONFIG, process=process)

    content = _tool_content(result)
    assert "Code execution output" in content
    assert "hello" in content
    assert "[exit" not in content


async def test_exec_node_timeout_returns_a_marker_and_does_not_halt() -> None:
    process = ScriptedExecProcess([(ExecTimedOut(output="partial work\n"), None)])
    state = AgentState(messages=[ai_with_code('print("long task")')], halted=False)

    runtime = exec_runtime(
        agent=fixture_slices(default_reader=defaults(sandbox__exec_timeout_seconds=60.0))
    )
    result = await exec_node(state, runtime, _CONFIG, process=process)

    assert result.goto == "claim"
    content = _tool_content(result)
    assert "Code execution output" in content
    assert "[timeout after 60s]" in content
    assert "[cancelled by user]" not in content
    assert cast(dict[str, object], result.update)["halted"] is False


async def test_exec_node_timeout_empty_output() -> None:
    process = ScriptedExecProcess([(ExecTimedOut(output=""), None)])
    state = AgentState(messages=[ai_with_code('print("x")')], halted=False)

    runtime = exec_runtime(
        agent=fixture_slices(default_reader=defaults(sandbox__exec_timeout_seconds=60.0))
    )
    result = await exec_node(state, runtime, _CONFIG, process=process)

    content = _tool_content(result)
    assert "[timeout after 60s]" in content
    assert "(no output)" in content


def test_streaming_textio_concurrent_writes() -> None:
    from meiva_harness.agent.graph.exec._stream import StreamingTextIO

    stream = StreamingTextIO(max_chars=1_000_000)
    n_writers = 4
    writes_per = 200
    payload = "x" * 100

    def writer() -> None:
        for _ in range(writes_per):
            stream.write(payload)

    threads = [threading.Thread(target=writer) for _ in range(n_writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    full = stream.getvalue()
    assert len(full) == n_writers * writes_per * len(payload)
    assert all(c == "x" for c in full)


async def test_exec_node_compaction_replaces_the_history_and_goes_on() -> None:
    process = ScriptedExecProcess(
        [(ExecCompacted(output="user prep work\n", summary="what matters"), None)]
    )
    state = AgentState(messages=[ai_with_code('meiva.self.compact("s")')], halted=False)
    observed: list[str] = []

    def observe(_message_id: str, message: BaseMessage) -> None:
        observed.append(message.text)

    context = replace(exec_runtime().context, observe_message=observe)

    result = await exec_node(state, Runtime(context=context), _CONFIG, process=process)

    update = cast(dict[str, object], result.update)
    assert result.goto == "init_context"
    assert update["halted"] is False
    [removal] = cast(list[object], update["messages"])
    assert isinstance(removal, RemoveMessage) and removal.id == REMOVE_ALL_MESSAGES
    reset = update["context_reset"]
    assert isinstance(reset, ContextReset)
    assert "what matters" in reset.tail[0].text
    assert reset.resume == "claim"
    # The live view still gets a result for the call, so it does not stay open.
    [shown] = observed
    assert "user prep work" in shown and "your context has been compacted" in shown


async def test_exec_node_terminate_and_restart_halt_without_a_marker() -> None:
    process = ScriptedExecProcess(
        [(ExecLifecycle(output="", kind=ExecLifecycleKind.RESTART), None)]
    )
    state = AgentState(messages=[ai_with_code("pass")], halted=False)

    result = await exec_node(state, exec_runtime(), _CONFIG, process=process)

    assert cast(dict[str, object], result.update)["halted"] is True
    content = _tool_content(result)
    assert "[cancelled by user]" not in content
    assert "[timeout after 60s]" not in content
    assert "[system halt]" not in content


async def test_exec_node_ordinary_exception_logs_exec_failed_at_info(
    loguru_records: LogRecords,
) -> None:
    process = ScriptedExecProcess(
        [
            (
                ExecCrashed(output="Traceback...\nValueError: boom\n", exc=ValueError("boom")),
                None,
            )
        ]
    )
    state = AgentState(messages=[ai_with_code('raise ValueError("boom")')], halted=False)

    result = await exec_node(state, exec_runtime(), _CONFIG, process=process)

    assert cast(dict[str, object], result.update)["halted"] is False
    assert len(loguru_records.extras(event="exec_failed")) == 1
    assert len(loguru_records.extras(event="exec_failed", level="INFO", message="ValueError")) == 1


_TOOL_CALL_AIMESSAGE = AIMessage(
    content="",
    tool_calls=[
        {"name": "execute_code", "args": {"code": "x = 1"}, "id": "tc-1", "type": "tool_call"}
    ],
    response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
    usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
)


async def test_exec_node_shield_turns_a_hung_process_into_a_timeout_result() -> None:
    class HangingProcess(ScriptedExecProcess):
        async def answer(
            self, call: ProcessCall, outcome: tuple[ExecResult, ResultPayload | None]
        ) -> tuple[ExecResult, ResultPayload | None]:
            await asyncio.Future[None]()
            raise AssertionError("unreachable")

    state = AgentState(messages=[HumanMessage(content="hi"), _TOOL_CALL_AIMESSAGE], halted=False)
    runtime = exec_runtime(
        agent=fixture_slices(default_reader=defaults(sandbox__exec_node_timeout_seconds=0.05)),
    )

    result = await exec_node_impl(
        state, runtime, _CONFIG, process=HangingProcess([(ExecDone(output=""), None)])
    )

    update = cast(dict[str, list[ToolMessage]], result.update)
    assert "timeout" in str(update["messages"][-1].content).lower()


async def test_exec_node_shield_does_not_fire_when_the_process_is_fast() -> None:
    state = AgentState(messages=[HumanMessage(content="hi"), _TOOL_CALL_AIMESSAGE], halted=False)
    runtime = exec_runtime(
        agent=fixture_slices(
            default_reader=defaults(
                sandbox__exec_node_timeout_seconds=10.0, sandbox__exec_timeout_seconds=30.0
            )
        ),
    )

    result = await exec_node_impl(
        state,
        runtime,
        _CONFIG,
        process=ScriptedExecProcess([(ExecDone(output="hello"), None)]),
    )

    update = cast(dict[str, list[ToolMessage]], result.update)
    assert "hello" in str(update["messages"][-1].content)
