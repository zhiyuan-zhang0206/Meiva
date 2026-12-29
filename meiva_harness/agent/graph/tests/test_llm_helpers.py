"""Shared llm node test doubles, and the permanent provider error fail-fast path."""

from __future__ import annotations

import random
from collections.abc import Mapping

import httpx2
import openai
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import ExecutionInfo, Runtime

from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home
from base.tests.agent_identity import fixture_identity
from meiva_harness.agent.graph.llm.node import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import ScriptedModel
from meiva_harness.agent.state import AgentState
from meiva_harness.context.turn.resources import HostedTurnResources
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.context.turn.tests.fixtures import hosted_resources as hosted_resources
from meiva_harness.lm.providers.registry import build_model_catalog


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


CONFIG: RunnableConfig = {"configurable": {"thread_id": "7"}}


# meiva:note
# Assembles the Runtime a node runs in. Without an admitted Meiva Harness turn on `resources` (the
# container/eval shape) nothing can interrupt it; a test that needs an interrupt binds a scripted
# stop authority to `resources`.
def make_runtime(
    *,
    resources: HostedTurnResources,
    llm: BaseChatModel | None = None,
    execution_info: ExecutionInfo | None = None,
    pins: Mapping[str, object] | None = None,
) -> Runtime[HarnessContext]:
    if llm is None:
        llm = ScriptedModel()
    ctx = HarnessContext(
        identity=fixture_identity(1),
        hosted_resources=resources,
        llm=llm,
        agent=AgentSlices.resolve(
            {"llm_model": "deepseek-flash", **(pins or {})}, default_reader=defaults()
        ),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
        rng=seeded_rng(),
    )
    return Runtime(context=ctx, execution_info=execution_info)


# ─────────── provider-error taxonomy: fail-fast (permanent) vs retry (transient) ───────────
# The status→ErrorClass mapping itself is covered exhaustively in
# meiva_harness/lm/tests/packages/lm/providers/test_provider_errors.py (classify_error). These drive the wiring
# through llm_node: a PERMANENT class becomes a fail-fast FatalProviderError, a
# TRANSIENT class re-raises for the retry loop.


class FakeProviderStatusError(openai.APIStatusError):
    """An actual SDK status error with a synthetic response."""

    def __init__(self, status_code: int, body: object = None) -> None:
        response = httpx2.Response(
            status_code, request=httpx2.Request("POST", "https://audit.invalid")
        )
        super().__init__(f"HTTP {status_code}", response=response, body=body)


async def test_llm_node_permanent_provider_error_fails_fast_with_structured_fields(
    hosted_resources: HostedTurnResources,
    loguru_records: LogRecords,
) -> None:
    """A PERMANENT provider error (HTTP 400 — bad request / context length /
    schema) raised mid-stream becomes a FatalProviderError carrying the
    classifier's structured (error_class, provider, status), and the structured
    `llm_provider_error` log lands error_class=permanent / status=400 / fatal=True.
    The retry loop excludes FatalProviderError, so the agent idles instead of
    burning the ~16-min backoff budget and dying."""
    from meiva_harness.agent.llm.errors import FatalProviderError

    fake_llm = ScriptedModel(scripts=[[FakeProviderStatusError(400)]])
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    with pytest.raises(FatalProviderError) as exc_info:
        await llm_node(
            state,
            make_runtime(
                resources=hosted_resources,
                llm=fake_llm,
            ),
            CONFIG,
            rng=_rng(),
        )

    assert exc_info.value.error_class == "permanent"
    assert exc_info.value.status == 400
    classify_logs = loguru_records.extras(event="llm_provider_error")
    assert len(classify_logs) == 1, "exactly one structured classification log per failed call"
    assert classify_logs[0]["error_class"] == "permanent"
    assert classify_logs[0]["status"] == 400
    assert classify_logs[0]["fatal"] is True
    # Every provider failure records an explicit billing verdict.
    assert classify_logs[0]["billing"] is False
    assert classify_logs[0]["model"] == "deepseek-flash"


class FakeOpenAIError(openai.APIStatusError):
    """Actual OpenAI SDK authority for configured fatal-type tests."""

    def __init__(self, body: object = None) -> None:
        response = httpx2.Response(429, request=httpx2.Request("POST", "https://audit.invalid"))
        super().__init__("fake error", response=response, body=body)
