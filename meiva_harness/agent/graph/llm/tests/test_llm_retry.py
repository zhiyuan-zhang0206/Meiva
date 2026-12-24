# meiva:note
# The llm node's own retry loop (meiva_harness/agent/graph/llm/_retry.py and node.py): which failures retry, the policy an agent's config and model give it, and the loop that applies it. The agent host builds ONE graph for every local agent, so the schedule is decided per failure from the agent's model and id, never from a graph-level policy. The timing arithmetic itself is in test_backoff.py.
from __future__ import annotations

import asyncio
import random
from dataclasses import replace
from uuid import UUID

import httpx2
import openai
import pytest
from langchain_core.exceptions import ModelConnectionError
from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.messages.tool import tool_call_chunk
from langchain_core.runnables import RunnableConfig

from base.api_contracts.harness.model.model_catalog import ModelSpec, ModelTuning
from base.host.env.tests.configuration import defaults, fixture_slices
from base.lm.usage.reading import UsageReading
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home
from meiva_harness.agent.graph.hooks.compact import CompactionFailedError
from meiva_harness.agent.graph.llm import node
from meiva_harness.agent.graph.llm._retry import record_remaining, retry_policy, retry_wait
from meiva_harness.agent.graph.llm.tests.llm_support import (
    NodeCommand,
    ScriptedModel,
    command_messages,
    end_turn_chunk,
    llm_runtime,
)
from meiva_harness.agent.llm.errors import (
    FatalLLMStreamError,
    FatalProviderError,
    LLMStreamCorruptedError,
    LLMStreamStallTimeoutError,
    LLMStreamTruncatedError,
)
from meiva_harness.agent.llm.failure_text import model_failure_text
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.usage_reading import reading_kwargs


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws; a seed names the draw a
# test expects.
def _seeded(seed: int) -> random.Random:
    return random.Random(seed)  # noqa: S311


_MODEL = "deepseek-flash"
# meiva:note
# agent_id.int % 1000 == 0: the transient schedule starts unshifted.
_ZERO_PHASE = UUID(int=1000)
_STATE = AgentState(messages=[HumanMessage(content="hi")], halted=False)
_QUICK = {
    "llm_retry_initial_interval_seconds": 0.01,
    "llm_retry_max_interval_seconds": 0.02,
}


def _policy(agent_id: UUID = _ZERO_PHASE, **pins: object):
    agent = fixture_slices({"llm_model": _MODEL, **pins}, default_reader=defaults())

    return retry_policy(agent, build_model_catalog(home=meiva_home()), agent_id)


def _wait(exc: Exception, failed: int = 1) -> float | None:
    return retry_wait(exc, failed, policy=_policy(), jitter_seconds=0.0)


def test_fatal_and_compaction_failures_are_never_retried() -> None:
    for exc in (
        FatalLLMStreamError("cap exhausted"),
        FatalProviderError("out of balance"),
        CompactionFailedError("summary retry budget exhausted"),
    ):
        assert _wait(exc) is None, type(exc).__name__


def test_transient_failures_are_retried_and_stalls_are_not() -> None:
    assert _wait(ModelConnectionError("network")) is not None
    assert _wait(LLMStreamStallTimeoutError("stall")) is None


def test_a_failure_that_recorded_a_spent_budget_ends_the_retries() -> None:
    exc = ModelConnectionError("budget exhausted")
    record_remaining(exc, 0.0)

    assert _wait(exc) is None


def test_the_model_caps_the_number_of_tries(model_catalog: ModelCatalog) -> None:
    catalog = replace(
        model_catalog,
        models={
            **model_catalog.models,
            "model-a": ModelSpec(provider="test", tuning=ModelTuning(llm_retry_max_attempts=2)),
            "model-b": ModelSpec(provider="test", tuning=ModelTuning(llm_retry_max_attempts=4)),
        },
    )

    def cap(model: str, **pins: object) -> int:
        agent = fixture_slices({"llm_model": model, **pins}, default_reader=defaults())
        return retry_policy(agent, catalog, UUID(int=1)).max_attempts

    assert (cap("model-a"), cap("model-b")) == (2, 4)
    assert cap("model-a", llm_retry_max_attempts=7) == 7


async def _node_run(
    model: ScriptedModel,
    *,
    model_catalog: ModelCatalog,
    thread: str = "1000",
    seed: int = 0,
    **pins: object,
) -> NodeCommand:
    runtime = llm_runtime(model, model_catalog=model_catalog, pins={**_QUICK, **pins})
    config: RunnableConfig = {"configurable": {"thread_id": thread}}
    return await node.llm_node(_STATE, runtime, config, rng=_seeded(seed))


async def test_the_node_retries_a_transient_failure_and_returns_the_next_success(
    model_catalog: ModelCatalog, loguru_records: LogRecords
) -> None:
    model = ScriptedModel(scripts=[[ModelConnectionError("a")], [end_turn_chunk("recovered")]])

    result = await _node_run(model, model_catalog=model_catalog)

    assert command_messages(result)[0].content == "recovered"
    assert model.scripts == []
    retries = loguru_records.events("llm_retry")
    assert [record["extra"]["outcome"] for record in retries] == ["succeeded"]


async def test_the_node_recovers_from_the_captured_openai_stream_overload(
    model_catalog: ModelCatalog,
) -> None:
    error = openai.APIError(
        "Our servers are currently overloaded. Please try again later.",
        request=httpx2.Request("POST", "https://audit.invalid"),
        body={"type": "service_unavailable_error"},
    )
    model = ScriptedModel(scripts=[[error], [end_turn_chunk("recovered")]])
    result = await _node_run(model, model_catalog=model_catalog)
    assert command_messages(result)[0].content == "recovered"
    assert model.scripts == []


@pytest.mark.parametrize(
    "error",
    [
        TypeError("programming error"),
        LLMStreamTruncatedError("truncated", stop_reason="length", output_tokens=3),
    ],
)
async def test_the_node_does_not_repeat_unknown_or_protocol_failures(
    error: Exception, model_catalog: ModelCatalog
) -> None:
    unreached = [end_turn_chunk("must not execute")]
    model = ScriptedModel(scripts=[[error], unreached])

    with pytest.raises(type(error)) as raised:
        await _node_run(model, model_catalog=model_catalog)

    assert raised.value is error
    assert model.scripts == [unreached]


async def test_an_unparseable_tool_call_costs_one_model_call_and_tells_the_user(
    model_catalog: ModelCatalog,
) -> None:
    broken = AIMessageChunk(
        content="",
        tool_call_chunks=[tool_call_chunk(name="execute_code", args="not json", id="c", index=0)],
        response_metadata={"model_provider": "openai", "status": "completed"},
        additional_kwargs=reading_kwargs(UsageReading(100, 10)),
    )
    unreached = [end_turn_chunk("must not execute")]
    model = ScriptedModel(scripts=[[broken], unreached])

    with pytest.raises(LLMStreamCorruptedError) as raised:
        await _node_run(model, model_catalog=model_catalog)

    assert model.scripts == [unreached]
    text = model_failure_text(raised.value, model=_MODEL, catalog=model_catalog)
    assert text is not None
    assert "gave no complete answer" in text
    assert "Send a message to try again" in text


async def test_the_node_gives_up_at_the_models_attempt_cap(model_catalog: ModelCatalog) -> None:
    model = ScriptedModel(scripts=[[ModelConnectionError(str(i))] for i in range(5)])

    with pytest.raises(ModelConnectionError) as raised:
        await _node_run(
            model,
            model_catalog=model_catalog,
            llm_retry_max_attempts=2,
        )

    assert str(raised.value) == "1"
    assert len(model.scripts) == 3


def test_the_node_never_retries_an_exit(model_catalog: ModelCatalog) -> None:
    """Not `Exception`s: they leave the loop at once, as they left the former policy's
    `retry_on`."""
    exc = SystemExit()
    unreached = [end_turn_chunk("must not run")]
    model = ScriptedModel(scripts=[[exc], unreached])

    with pytest.raises(type(exc)):
        asyncio.run(_node_run(model, model_catalog=model_catalog))

    assert model.scripts == [unreached]
