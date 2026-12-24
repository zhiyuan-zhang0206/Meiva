"""Llm helpers cases: llm node billing error logs billing vendor."""

from __future__ import annotations

import random
import time

import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatResult
from pydantic import SkipValidation

from base.lm.usage.reading import UsageReading
from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva.support.turn_resources import HostedTurnResources
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources
from meiva_harness.agent.graph import llm_node
from meiva_harness.agent.graph.llm.node import Attempt, llm_attempt
from meiva_harness.agent.graph.llm.tests.llm_support import ScriptedModel
from meiva_harness.agent.graph.tests.test_llm_helpers import (
    CONFIG,
    FakeOpenAIError,
    FakeProviderStatusError,
    make_runtime,
)
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.errors import is_retryable_provider_error
from meiva_harness.lm.usage_reading import reading_kwargs


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


# meiva:note
# A configured-fatal error type triggers `_consume_llm`'s one non-streaming fallback; the fallback
# fails the same way, so the error survives to the classify block instead of the fallback masking it.
class _FallbackFailsModel(ScriptedModel):
    fallback_error: SkipValidation[BaseException]

    async def _agenerate(self, *args: object, **kwargs: object) -> ChatResult:
        raise self.fallback_error


async def test_llm_node_billing_error_logs_billing_vendor_and_model(
    hosted_resources: HostedTurnResources,
    loguru_records: LogRecords,
) -> None:
    """Provider 402 logs the billing flag, vendor, and model for alert routing."""
    from meiva_harness.agent.llm.errors import FatalProviderError

    fake_llm = ScriptedModel(scripts=[[FakeProviderStatusError(402)]])
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    with pytest.raises(FatalProviderError) as exc_info:
        await llm_node(
            state,
            make_runtime(
                resources=hosted_resources,
                llm=fake_llm,
                pins={"llm_model": "deepseek-flash"},
            ),
            CONFIG,
            rng=_rng(),
        )

    assert "out of credit or quota" in str(exc_info.value)
    assert "vendor=deepseek" in str(exc_info.value)
    classify_logs = loguru_records.extras(event="llm_provider_error")
    assert len(classify_logs) == 1
    extra = classify_logs[0]
    assert extra["billing"] is True
    assert extra["status"] == 402
    assert extra["vendor"] == "deepseek"
    assert extra["model"] == "deepseek-flash"


async def test_llm_node_transient_provider_error_propagates_for_retry(
    hosted_resources: HostedTurnResources,
) -> None:
    """A TRANSIENT provider error (HTTP 500) is re-raised as-is — NOT wrapped in
    FatalProviderError — so the node's retry loop retries it. Fail-fast is
    reserved for permanent classes; a transient blip must keep retrying."""
    from meiva_harness.agent.llm.errors import FatalProviderError

    fake_llm = ScriptedModel(scripts=[[FakeProviderStatusError(500)]])
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    runtime = make_runtime(
        resources=hosted_resources,
        llm=fake_llm,
    )
    with pytest.raises(FakeProviderStatusError) as exc_info:
        await llm_attempt(state, runtime, CONFIG, Attempt(1, time.time()))
    assert not isinstance(exc_info.value, FatalProviderError)
    assert is_retryable_provider_error(exc_info.value)


async def test_llm_node_configured_fatal_error_type_fails_fast(
    hosted_resources: HostedTurnResources,
) -> None:
    """A configured fatal error *type* (e.g. engine_overloaded_error) surfacing on
    a transient-nature status (429) still fails fast: retrying an overloaded engine
    in-turn is futile, so it becomes a FatalProviderError (error_class records the
    transient nature; fatal=True records the fail-fast action)."""
    from meiva_harness.agent.llm.errors import FatalProviderError

    exc = FakeProviderStatusError(
        429, {"error": {"type": "engine_overloaded_error", "message": "overloaded"}}
    )
    fake_llm = _FallbackFailsModel(scripts=[[exc]], fallback_error=exc)
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    with pytest.raises(FatalProviderError) as exc_info:
        await llm_node(
            state,
            make_runtime(
                resources=hosted_resources,
                llm=fake_llm,
                pins={"llm_fatal_provider_error_types": "engine_overloaded_error"},
            ),
            CONFIG,
            rng=_rng(),
        )
    assert exc_info.value.error_class == "transient"
    assert exc_info.value.status == 429


def test_parse_provider_error_type_body_not_dict() -> None:
    """Exception with body as a non-dict (string, list) returns None."""
    from meiva_harness.agent.llm.errors import parse_provider_error_type

    exc = FakeOpenAIError("not a dict")  # type: ignore[arg-type]
    assert parse_provider_error_type(exc) is None


async def test_llm_usage_event_carries_latency_ms(
    hosted_resources: HostedTurnResources,
    loguru_records: LogRecords,
) -> None:
    """The whole-call wall-clock lands on the llm_usage agent_event.

    `_stream_llm` stamps `handler.llm_latency_ms` after the call
    completes, and `_finalize_turn_observability` forwards it to
    `log_llm_usage(latency_ms=...)` — the ops monitor panel's latency/TPS
    source. A real stream (one chunk with a usage reading) must produce an
    llm_usage record with a positive latency_ms in its payload extras.
    """

    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(
                    content="hi",
                    response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                    additional_kwargs=reading_kwargs(UsageReading(10, 5)),
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)
    await llm_node(
        state,
        make_runtime(
            resources=hosted_resources,
            llm=fake_llm,
        ),
        CONFIG,
        rng=_rng(),
    )

    usage = loguru_records.extras(event="llm_usage")
    assert len(usage) == 1, "exactly one llm_usage record per completed call"
    lat = usage[0]["latency_ms"]
    assert isinstance(lat, float) and lat > 0, (
        f"latency_ms should be a positive ms float, got {lat!r}"
    )
    assert usage[0]["model"] == "deepseek-flash"
    assert usage[0]["agent_id"] == agent_uuid(1)
