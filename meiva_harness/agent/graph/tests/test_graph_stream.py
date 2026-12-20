"""agent/graph.py streaming behavior tests (async).

mock `BaseChatModel.astream` returns async chunk iterator + AsyncMock redis, validate:
  - llm_node first publishes a code_start
  - each chunk publishes a code_delta (content = chunk.content)
  - llm_node returns AIMessage.content = all chunks concatenated
  - exec_node publishes exec_start at the start
  - exec_node publishes output after finishing

Assert using `EVENT_ADAPTER.validate_json` deserialization——same code path as UI tailer,
if any side field changes, the other side test will turn red."""

import random
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import Command

from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home, resolve_meiva_home
from meiva.support.context import MeivaContext
from meiva.support.context.identity import AgentIdentity
from meiva.support.turn_resources import HostedTurnResources
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources
from meiva.tests.fixtures.pin_agent import snapshot_clients
from meiva_harness.agent.graph import exec_node, llm_node
from meiva_harness.agent.graph.exec.output import overflow_dir
from meiva_harness.agent.graph.exec.process import SubprocessExecProcess
from meiva_harness.agent.graph.exec.tests.process_inputs import live_parent_facts
from meiva_harness.agent.graph.llm.tests.llm_support import ScriptedModel
from meiva_harness.agent.graph.tests.node_output import messages_of
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.providers.registry import build_model_catalog


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


# meiva:note
# Assembles the Runtime a node runs in. The turn has no inbound queue (the container/eval shape),
# so nothing can interrupt it and it touches no database.
def _make_runtime(
    hosted_resources: HostedTurnResources,
    *,
    llm: BaseChatModel | None = None,
    agent_id: int = 7,
    config_defaults: Mapping[str, object] | None = None,
) -> Runtime[MeivaContext]:
    if llm is None:
        llm = ScriptedModel()
    ctx = MeivaContext(
        meiva_home=resolve_meiva_home(),
        hosted_resources=hosted_resources,
        llm=llm,
        agent=fixture_slices(default_reader=defaults(**(config_defaults or {}))),
        clients=snapshot_clients(),
        identity=AgentIdentity(agent_id=agent_id, owns_loop=True),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
        rng=seeded_rng(),
    )
    return Runtime(context=ctx)


def _ai_with_code(code: str) -> AIMessage:
    """Single tool reconstructed wire format: AIMessage with execute_code tool_call."""
    return AIMessage(
        content="",
        tool_calls=[{"name": "execute_code", "args": {"code": code}, "id": "call_test"}],
    )


async def test_llm_node_collects_chunks_into_final_message(
    hosted_resources: HostedTurnResources,
) -> None:
    """llm_node merges streaming chunks into AIMessage into state.messages.

    The stream observer's per-chunk measurements are tested in meiva_harness/agent/graph/tests/test_callbacks.py;
    this test only verifies node's chunk-to-AIMessage merging semantics.
    """
    # Last chunk carries usage_metadata——real provider stream tail has this shape,
    # llm_node internally assert final_msg.usage_metadata must exist (fail-fast guard new generated
    # AIMessage metadata not empty).
    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(content="hello "),
                AIMessageChunk(content="from "),
                AIMessageChunk(
                    content="agent",
                    response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                    usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="hello")], halted=False)
    config: RunnableConfig = {"configurable": {"thread_id": "7"}}

    result = await llm_node(
        state,
        _make_runtime(hosted_resources=hosted_resources, llm=fake_llm),
        config,
        rng=_rng(),
    )

    assert isinstance(result, Command)
    assert messages_of(result)[0].content == "hello from agent"


# meiva:note
# (last_active_at set, last_message_text, corpse marker still set) of the agent's row.
async def test_llm_node_dispatches_chunks_to_handler_with_anthropic_shape(
    hosted_resources: HostedTurnResources,
) -> None:
    """ChatAnthropic + bind_tools real chunk shape (content is list-of-blocks,
    not string) goes through _stream loop → observer.process_chunk, whose per-block timing the
    committed AIMessage carries.

    Regression guard: early llm_node went through LangChain `on_llm_new_token` callback,
    after switching to ChatAnthropic callback never fires (`isinstance(content, str)` always
    False, see langchain_anthropic/chat_models.py:1267). This test uses real anthropic chunk
    shape to guard the inline dispatch path.
    """
    fake_llm = ScriptedModel(
        scripts=[
            [
                # message_start: empty content
                AIMessageChunk(content=[]),
                # thinking_delta
                AIMessageChunk(content=[{"type": "thinking", "thinking": "planning", "index": 0}]),
                # text_delta
                AIMessageChunk(content=[{"type": "text", "text": "hi", "index": 1}]),
                # tool_use start: content=[tool_use block] + tool_call_chunks=[args=""]
                AIMessageChunk(
                    content=[
                        {
                            "type": "tool_use",
                            "id": "call_1",
                            "name": "execute_code",
                            "input": {},
                            "index": 2,
                        }
                    ],
                    tool_call_chunks=[
                        {"name": "execute_code", "args": "", "id": "call_1", "index": 2},
                    ],
                ),
                # input_json_delta: tool_call_chunks carry partial JSON delta
                AIMessageChunk(
                    content=[],
                    tool_call_chunks=[
                        {"name": None, "args": '{"code":"x"}', "id": None, "index": 2},
                    ],
                ),
                # tail message_delta with usage info
                AIMessageChunk(
                    content=[],
                    response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
                    usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)
    config: RunnableConfig = {"configurable": {"thread_id": "7"}}

    result = await llm_node(
        state,
        _make_runtime(hosted_resources=hosted_resources, llm=fake_llm),
        config,
        rng=_rng(),
    )

    kwargs = messages_of(result)[0].additional_kwargs
    # Thinking, text and code each streamed through the observer: block 0 was timed as
    # reasoning, and every block (thinking 0, text 1, code 2) recorded its end.
    reasoning = cast(dict[str, int], kwargs["meiva_reasoning_ms_by_block"])
    ended = cast(dict[str, str], kwargs["meiva_block_ended_at"])
    assert set(reasoning) == {"0"}
    assert set(ended) == {"0", "1", "2"}


async def test_llm_node_preserves_usage_metadata(
    hosted_resources: HostedTurnResources,
) -> None:
    """usage_metadata must be on the final AIMessage——evals / cost tracking all rely on this
    field. If someday llm_node falls back to only concatenating content without accumulating AIMessageChunk, this
    test will turn red."""
    # Last chunk carries usage_metadata——real Anthropic stream has this
    # shape (usage in message_delta event, lands on last chunk)
    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(content="print(1)"),
                AIMessageChunk(
                    content="",
                    response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                    usage_metadata={
                        "input_tokens": 42,
                        "output_tokens": 7,
                        "total_tokens": 49,
                    },
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="go")], halted=False)
    config: RunnableConfig = {"configurable": {"thread_id": "7"}}

    result = await llm_node(
        state,
        _make_runtime(hosted_resources=hosted_resources, llm=fake_llm),
        config,
        rng=_rng(),
    )

    assert isinstance(result, Command)
    msg = messages_of(result)[0]
    assert isinstance(msg, AIMessage)
    assert msg.content == "print(1)"
    assert msg.usage_metadata == {"input_tokens": 42, "output_tokens": 7, "total_tokens": 49}


async def test_exec_node_output_uses_wrap_code_output_envelope(
    hosted_resources: HostedTurnResources,
) -> None:
    """exec_node after normal completion, appended HumanMessage uses wrap_code_output
    envelope('Code execution output:' prefix), no longer old '[exec output]\\n...'
    format; envelope without [exit N] line(exit code goes through ToolMessage metadata)."""
    # print + flush ensures stdout has content
    state = AgentState(
        messages=[_ai_with_code("import sys; print('envelope_test'); sys.stdout.flush()")],
        halted=False,
    )
    config: RunnableConfig = {"configurable": {"thread_id": "7"}}

    result = await exec_node(
        state,
        _make_runtime(hosted_resources=hosted_resources),
        config,
        process=SubprocessExecProcess(live_parent_facts(), rng=_rng()),
    )

    assert isinstance(result, Command)
    msg = messages_of(result)[0]
    assert isinstance(msg.content, str)
    content = msg.content
    # New format
    assert content.startswith("Code execution output"), (
        f"expected wrap_code_output format, got: {content[:60]!r}"
    )
    assert "envelope_test" in content
    assert "[exit" not in content
    # exec wall-clock captured (drives the 'ran in Xs' chip); a real run is
    # non-negative ms — just assert the contract that the field is populated.
    assert isinstance(msg.additional_kwargs["meiva_exec_ms"], int)
    assert msg.additional_kwargs["meiva_exec_ms"] >= 0
    # Old format should not appear
    assert not content.startswith("[exec output]")


async def test_exec_node_protects_archives_referenced_by_its_current_state(
    unit_home: Path,
    hosted_resources: HostedTurnResources,
) -> None:
    """A real child exec cannot evict the previous output still in Meiva Harness context."""
    # Bodies exceed the 300-line soft-crop trigger; the new body stays under
    # exec_output_max_chars so a reference-protected skip leaves it fully
    # inline (6 x "old payload " = 72 chars + newline -> 340 lines, 24,820 chars).
    old_body = ("old payload " * 6 + "\n") * 340
    new_body = ("new payload " * 6 + "\n") * 340
    runtime = _make_runtime(
        hosted_resources,
        config_defaults={"sandbox__exec_output_crop_archive_max_bytes": len(old_body)},
    )
    config: RunnableConfig = {"configurable": {"thread_id": "7"}}

    first = await exec_node(
        AgentState(
            messages=[_ai_with_code("print(('old payload ' * 6 + '\\n') * 340, end='')")],
            halted=False,
        ),
        runtime,
        config,
        process=SubprocessExecProcess(live_parent_facts(), rng=_rng()),
    )
    prior_output = messages_of(first)[0]
    directory = overflow_dir(7, home=resolve_meiva_home())
    archive = next(directory.glob("crop_*.txt"))
    state = AgentState(
        messages=[
            prior_output,
            _ai_with_code("print(('new payload ' * 6 + '\\n') * 340, end='')"),
        ],
        halted=False,
    )
    result = await exec_node(
        state, runtime, config, process=SubprocessExecProcess(live_parent_facts(), rng=_rng())
    )

    assert new_body in messages_of(result)[0].content
    assert archive.read_text() == old_body
    assert list(directory.glob("crop_*.txt")) == [archive]


# Removed test_exec_node_cancel_output_uses_wrap_code_output_cancelled——it used
# mock _run_in_subprocess synchronously throw SubprocessCancelledPartial simulating cancel.
# After Step 2 cancel-in-node RAII exec_node no longer catches top-level
# SubprocessCancelledPartial (task.cancel() path deleted); real cancel goes through
# cancel_event race → _cancel_subprocess_task internal catch. Coverage path see
# meiva_harness/agent/graph/exec/tests/test_cancel.py::test_exec_node_cancel_event_race_captures_partial_stdout
