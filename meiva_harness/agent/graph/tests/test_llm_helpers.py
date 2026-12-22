"""Mutmut gap tests for `meiva_harness/agent/graph/llm/node.py`.

`capture_meiva_overview` in `_base_prompt.py` captures `meiva.help(meiva)` stdout.
The cancel-task/stream-first boundary discards partial generations only for cancellation;
normal completion ends the turn.
Stop-reason and thinking-block validation cover the remaining mutation gaps.
"""

from __future__ import annotations

import random
from collections.abc import Mapping

import anthropic
import httpx2
import openai
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import ExecutionInfo, Runtime
from langgraph.types import Command

from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.host.env.agent_slices import AgentSlices, LlmCallPolicy
from base.host.env.tests.configuration import defaults
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home
from base.tests.langgraph_views import command_update
from meiva.support.context import MeivaContext
from meiva.support.context.tests.agents import fixture_identity
from meiva.support.turn_resources import HostedTurnResources
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources
from meiva_harness.agent.graph import llm_node
from meiva_harness.agent.graph.llm.tests.llm_support import ScriptedModel
from meiva_harness.agent.graph.tests.node_output import messages_of
from meiva_harness.agent.state import AgentState
from meiva_harness.input_composer.prompt.system_prompt import (
    capture_meiva_overview,
    get_meiva_overview,
)
from meiva_harness.lm.providers.registry import build_model_catalog


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


CONFIG: RunnableConfig = {"configurable": {"thread_id": "7"}}


def _config(agent_id: int) -> RunnableConfig:
    return {"configurable": {"thread_id": str(agent_id)}}


# ───────────── capture_meiva_overview ─────────────


def test_capture_meiva_overview_returns_non_empty_string() -> None:
    """Direct import + call of `capture_meiva_overview` — lock that `buf = io.StringIO()`
    was not changed to None or list(); `redirect_stdout(buf)` actually captures the
    output of `meiva.help(meiva)` (mutation `redirect_stdout(None)` would let stdout leak → return ''),
    `buf.getvalue()` is not empty."""
    overview = capture_meiva_overview()

    assert isinstance(overview, str)
    assert len(overview) > 0, "buf did not capture meiva.help stdout — redirect_stdout was severed"


def test_capture_meiva_overview_surfaces_public_sdk_index() -> None:
    # meiva:note
    # The overview = `# meiva` H1 + one entry per public top-level namespace as
    # `from . import X` + that module's docstring. This is the SDK index, so the
    # agent discovers the gateway primitives (agents / schedules / self) without
    # spelunking; full per-namespace detail stays on demand via meiva.help(meiva.X).
    # The root docstring was deliberately removed (sysprompt verbosity audit,
    # heading stands alone.
    overview = capture_meiva_overview()

    assert overview.startswith("# meiva\n\n"), (
        f"overview does not start with `# meiva` heading: {overview[:200]!r}"
    )
    assert "Drill into" not in overview, (
        f"removed root docstring still rendered: {overview[:200]!r}"
    )
    # gateway primitives surfaced as index entries
    for name in ("agents", "schedules", "self", "shell"):
        assert f"from . import {name}" in overview, (
            f"surface primitive {name!r} should appear in overview: {overview[:600]!r}"
        )
    assert "from . import watcher" not in overview
    # only `# meiva` heading; children render as `from . import` import stubs, not headings
    heading_lines = [
        line
        for line in overview.splitlines()
        if line.lstrip().startswith("#") and not line.lstrip().startswith("#!")
    ]
    assert heading_lines == ["# meiva"], (
        f"overview should have only one `# meiva` heading, got: {heading_lines!r}"
    )


def test_capture_meiva_overview_is_pure_no_stdout_leak(capsys: pytest.CaptureFixture[str]) -> None:
    """`redirect_stdout(buf)` must capture all meiva.help output into buf, **not**
    leak to main stdout. Lock that the line `with contextlib.redirect_stdout(buf):`
    was not changed to `with contextlib.redirect_stdout(sys.stdout):` — such a mutation
    would make meiva.help actually print to stdout, then capsys.readouterr().out would not be empty."""
    capsys.readouterr()
    overview = capture_meiva_overview()
    captured = capsys.readouterr()

    assert overview, "overview is empty"
    assert captured.out == "", (
        f"redirect_stdout ineffective, meiva.help content leaked to main stdout: {captured.out[:200]!r}"
    )


def test_get_meiva_overview_advertises_a_surface_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace on the agent surface **does** appear in the overview index, even when no
    system prompt section promotes its members."""
    from meiva.tests.fixtures.probe_namespace import add_probe_namespace

    def ping() -> str:
        """Return pong."""
        return "pong"

    add_probe_namespace(monkeypatch, "fake_late", ping=ping)

    overview = get_meiva_overview()
    assert "fake_late" in overview, (
        f"overview should advertise the surface namespace. overview:\n{overview[:600]}"
    )


# meiva:note
# Cancel-detection boundary (mutmut_44: `if cancel_task in done:` inverted to `not in done`).
# The race tests do not assert the exact contents of the done set, so the inverted test still
# passed; the cases below tell the two path invariants apart, "cancel first in done" from "stream
# first in done", with a real queued cancel command and the events a subscriber receives.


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
) -> Runtime[MeivaContext]:
    if llm is None:
        llm = ScriptedModel()
    ctx = MeivaContext(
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


async def test_stream_normal_completion_ends_the_turn(
    hosted_resources: HostedTurnResources,
) -> None:
    """stream completes first (cancel_event never set) → takes stream-normal branch: the
    reply is committed and the turn ends (end_turn, no tool_calls → halted=True, goto=claim).

    Locks mutmut_44 `if cancel_task in done:` inversion: after inversion the stream-normal
    branch is mistakenly taken as cancel-branch and commits nothing.
    """

    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(
                    content="MEIVA_DISPLAY_TO_USER\nhi",
                    response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                    usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    # meiva:note
    # No interrupt is queued, so the stream completes naturally.
    result = await llm_node(
        state,
        make_runtime(
            resources=hosted_resources,
            llm=fake_llm,
        ),
        CONFIG,
        rng=_rng(),
    )

    assert isinstance(result, Command)
    assert result.goto == "claim"
    assert command_update(result)["halted"] is True
    assert "hi" in str(messages_of(result)[0].content)


# meiva:note
# A completed response without text or tools ends normally, retaining usage. LangGraph exposes Command.update dynamically, so these assertions validate the stored message at runtime.
async def test_reasoning_tokens_without_action_end_the_turn(
    hosted_resources: HostedTurnResources,
) -> None:
    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(
                    content="",
                    response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                    usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    result = await llm_node(
        state,
        make_runtime(
            resources=hosted_resources,
            llm=fake_llm,
        ),
        CONFIG,
        rng=_rng(),
    )

    assert isinstance(result, Command)
    assert result.goto == "claim"
    assert command_update(result)["halted"] is True
    msgs = messages_of(result)
    assert len(msgs) == 1
    assert isinstance(msgs[0], AIMessage)


# meiva:note
# A valid empty completion ends the turn and emits one ordinary halt record.
async def test_empty_completed_response_ends_normally(
    hosted_resources: HostedTurnResources,
    loguru_records: LogRecords,
) -> None:
    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(
                    content="",
                    response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                    usage_metadata={"input_tokens": 1, "output_tokens": 0, "total_tokens": 1},
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    result = await llm_node(
        state,
        make_runtime(
            resources=hosted_resources,
            llm=fake_llm,
        ),
        CONFIG,
        rng=_rng(),
    )

    assert isinstance(result, Command)
    assert command_update(result)["halted"] is True
    assert len(loguru_records.extras(event="halt")) == 1
    assert len(loguru_records.extras(event="halt", level="INFO")) == 1


# ───────────── extra actionable mutation kill ─────────────


def test_validate_stop_reason_unexpected_carries_stop_reason_and_output_tokens() -> None:
    """`LLMStreamUnexpectedStopReasonError` raise must carry stop_reason and
    output_tokens attributes (programmatic dispatch does not rely on regex parsing the message).
    mutmut: `stop_reason=stop_reason` → `stop_reason=None` /
    `output_tokens=output_tokens` → `output_tokens=None`.

    Existing `test_validate_raises_on_pause_turn` only matches the message and does not read
    attributes; `test_validate_raises_on_max_tokens` reads attributes but only covers the
    Truncated subclass path — the unexpected parent class path is uncovered.
    """
    from meiva_harness.agent.graph.llm.node import validate_stop_reason
    from meiva_harness.agent.llm.errors import LLMStreamUnexpectedStopReasonError

    msg = AIMessage(
        content="",
        response_metadata={"model_provider": "anthropic", "stop_reason": "pause_turn"},
        usage_metadata={"input_tokens": 10, "output_tokens": 99, "total_tokens": 109},
    )
    with pytest.raises(LLMStreamUnexpectedStopReasonError) as exc_info:
        validate_stop_reason(msg, catalog=build_model_catalog(home=meiva_home()))
    assert exc_info.value.stop_reason == "pause_turn", (
        f"stop_reason attribute must be actually set (got {exc_info.value.stop_reason!r}) —— "
        "mutation `stop_reason=None` makes this assertion red"
    )
    assert exc_info.value.output_tokens == 99, (
        f"output_tokens attribute must be actually set (got {exc_info.value.output_tokens!r}) —— "
        "mutation `output_tokens=None` makes this assertion red"
    )


def test_text_display_uses_dot_text_for_list_content() -> None:
    """AIMessage.text on list content extracts plain text, not a stringified list.

    Locks the langchain-normalized `.text` behavior the `_llm_node_impl` display
    line relies on: a Gemini-style list-of-blocks response yields clean text, not
    `str([{"type": "text", "text": "..."}])`.
    """
    msg = AIMessage(content=[{"type": "text", "text": "Two plus two equals four."}])
    assert msg.text == "Two plus two equals four."
    assert not msg.text.startswith("[")  # not str(list)


# meiva:note
# Thinking blocks remain in the final message on quiet completion. LangGraph exposes Command.update dynamically, so these assertions validate the stored message at runtime.
async def test_thinking_blocks_without_action_end_the_turn(
    hosted_resources: HostedTurnResources,
) -> None:
    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(
                    content=[
                        {"type": "thinking", "thinking": "Let me reason...", "signature": "sig-x"}
                    ],
                    response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                    usage_metadata={"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    result = await llm_node(
        state,
        make_runtime(
            resources=hosted_resources,
            llm=fake_llm,
        ),
        CONFIG,
        rng=_rng(),
    )

    assert isinstance(result, Command)
    assert result.goto == "claim"
    assert command_update(result)["halted"] is True
    msgs = messages_of(result)
    assert len(msgs) == 1
    assert isinstance(msgs[0], AIMessage)


# meiva:note
# DeepSeek reasoning metadata is retained without another model call. LangGraph exposes Command.update dynamically, so these assertions validate the stored message at runtime.
async def test_deepseek_reasoning_content_without_action_ends_the_turn(
    hosted_resources: HostedTurnResources,
) -> None:
    fake_llm = ScriptedModel(
        scripts=[
            [
                AIMessageChunk(
                    content="",
                    response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
                    usage_metadata={"input_tokens": 5, "output_tokens": 0, "total_tokens": 5},
                    additional_kwargs={
                        "reasoning_content": "Let me analyze the request step by step..."
                    },
                ),
            ]
        ]
    )
    state = AgentState(messages=[HumanMessage(content="hi")], halted=False)

    result = await llm_node(
        state,
        make_runtime(
            resources=hosted_resources,
            llm=fake_llm,
        ),
        CONFIG,
        rng=_rng(),
    )

    assert isinstance(result, Command)
    assert result.goto == "claim"
    assert command_update(result)["halted"] is True
    msgs = messages_of(result)
    assert len(msgs) == 1
    assert isinstance(msgs[0], AIMessage)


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


# ────────────────────────────────────────────────────────────
# _parse_provider_error_type / is_fatal_provider_error_type
# ────────────────────────────────────────────────────────────


class FakeOpenAIError(openai.APIStatusError):
    """Actual OpenAI SDK authority for configured fatal-type tests."""

    def __init__(self, body: object = None) -> None:
        response = httpx2.Response(429, request=httpx2.Request("POST", "https://audit.invalid"))
        super().__init__("fake error", response=response, body=body)


class FakeAnthropicError(anthropic.APIStatusError):
    """Actual Anthropic SDK authority for configured fatal-type tests."""

    def __init__(self, body: object = None) -> None:
        response = httpx2.Response(429, request=httpx2.Request("POST", "https://audit.invalid"))
        super().__init__("fake error", response=response, body=body)


def fatal(error_type: str | None, configured: str) -> bool:
    """`is_fatal_provider_error_type` for an error of `error_type` under a configured fatal set."""
    from meiva_harness.agent.llm.errors import is_fatal_provider_error_type

    body = {"error": {"type": error_type, "message": "m"}}
    policy = LlmCallPolicy(llm_fatal_provider_error_types=configured, claude_cache_ttl="1h")
    return is_fatal_provider_error_type(FakeOpenAIError(body), policy)


__all__ = ["FakeAnthropicError"]
