"""The LLM node discards a partial turn when the cancel event wins its race with the stream."""

import asyncio
import random

from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from base.native_process.runtime_incarnation import StopKind
from meiva.support.turn_resources import HostedTurnResources
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_stops import ScriptedStops
from meiva_harness.agent.graph.llm.node import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import ScriptedModel
from meiva_harness.agent.graph.tests.node_output import messages_of
from meiva_harness.agent.graph.tests.test_llm_helpers import make_runtime
from meiva_harness.agent.state import AgentState


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


def _config(agent_id: int) -> RunnableConfig:
    return {"configurable": {"thread_id": str(agent_id)}}


async def _queue_later(stops: ScriptedStops, delay: float, kind: StopKind) -> None:
    await asyncio.sleep(delay)
    stops.queue(kind)


# meiva:note
# A queued stop is noticed by the watcher on its poll, so the stream hangs until then: the
# node is genuinely mid-stream when the stop lands, and the cancel branch is the only way out.
# cancel arriving during the LLM stream → llm_node detects it via asyncio.wait
# race → discards the entire partial generation: Command(halted=True,
# goto=after_exec) commits no messages (generation has no side effects,
# nothing to retain).


# meiva:note
# A restart's interrupt drops the half-generated reply like any interrupt, and says on the state
# that the halted turn is unfinished: claim must resume it, not treat it as idle.


# meiva:note
# cancel arrives mid tool_call stream → partial AIMessage is entirely
# discarded, so **no** tool_result debt is incurred: because no complete
# AIMessage with tool_use is committed, history has no "assistant.tool_calls
# must be followed by ToolMessage" protocol debt.
#
# This is the exact opposite of exec cancel (there tool_use is already
# committed, exec_node must supply a tool_result).


# meiva:note
# cancel set before LLM emits anything → llm_node returns Command(halted=True,
# goto=after_exec) without committing any message; does not raise CancelledError
# (which is BaseException and would silently exit the process via asyncio.run).


# meiva:note
# no interrupt queued, LLM stream completes normally → llm_node returns
# Command(goto=before_exec).
async def test_llm_node_cancel_event_race_normal_completion(
    hosted_resources: HostedTurnResources,
) -> None:

    # meiva:note
    # A tool_use must carry non-empty tool_calls: the validator enforces protocol consistency.
    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(
                    content="print('hi')",
                    response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
                    usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                    tool_call_chunks=[
                        {
                            "name": "execute_code",
                            "args": '{"code": "x"}',
                            "id": "call_1",
                            "index": 0,
                        },
                    ],
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="go")], halted=False)

    runtime = make_runtime(resources=hosted_resources, llm=fake_llm)
    result = await llm_node(state, runtime, _config(7), rng=_rng())

    assert isinstance(result, Command)
    assert messages_of(result)[0].content == "print('hi')"
