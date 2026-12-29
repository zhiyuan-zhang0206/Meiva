"""Compact tool tests.

`meiva_harness/agent/graph/hooks/compact.py` exports:
- `generate_summary(messages, llm) -> summary`: pure function (called by claim node processing
  inbound kind compact_request; also called internally by auto-compact hook). Request =
  whole conversation reused byte-for-byte (original SystemMessage + all content + same
  bind_tools(execute_code)) + a final COMPACTION_INSTRUCTION — hits prefix cache.
  Returns summary text (response.text; block content extracts text blocks; thinking excluded).
  LLM returns empty text (tool_use-only blocks, empty string) → RuntimeError; conversation empty → ValueError.
- `auto_compact_for_llm` built-in before_llm hook — when over threshold runs generate_summary,
  replaces entire history with `[system, summary]` (leaves no raw tail). Short summary retries ≤
  COMPACT_MAX_ATTEMPTS, still short then fail-fast. On success emits CompactDone.

After compact, history = `[RemoveAll, SystemMessage, HumanMessage(header+summary)]` —
summary is complete memory; framework no longer appends any original messages (no tail).
"""

from pathlib import Path

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from base.clock.tests.fakes import system_clock
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home, resolve_meiva_home
from base.tests.agent_identity import fixture_identity
from meiva_harness.agent.graph.hooks.compact import auto_compact_for_llm
from meiva_harness.agent.state import AgentState, ContextReset
from meiva_harness.agent.tests.scripted_model import ScriptedChatModel
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning


# meiva:note
# A model that answers the compaction summary call (the same tool binding as the main llm node, streamed) with `summary_text`, or with an explicitly passed response.
def _fake_llm(
    summary_text: str = "fake summary", *, response: AIMessage | None = None
) -> ScriptedChatModel:
    return ScriptedChatModel(
        replies=[response if response is not None else AIMessage(content=summary_text)]
    )


# A summary that clears COMPACT_MIN_SUMMARY_CHARS — the auto-compact hook retries
# anything shorter, so tests exercising the success path must return one this long.
_LONG_SUMMARY = "## Requests\nfollow the template. " * 60


def _runtime_with_llm(llm: BaseChatModel) -> Runtime[HarnessContext]:
    # These unit tests have no DB and no inbox: the container-mode context.
    ctx = HarnessContext(
        identity=fixture_identity(1),
        meiva_home=resolve_meiva_home(),
        user_home=Path.home(),
        llm=llm,
        agent=fixture_slices(
            None,
            default_reader=defaults(),
        ),
        catalog=with_compact_tuning(build_model_catalog(home=meiva_home()), hard=1e-6, soft=1e-6),
        clock_factory=system_clock,
    )
    return Runtime(context=ctx)


def _fake_config() -> RunnableConfig:
    """Minimal config with agent_id=1 — hook's three-argument signature requires passing config."""
    return {"configurable": {"thread_id": "1"}}


# --- generate_summary tests ---


# --- auto_compact_for_llm hook tests ---


def _over_threshold_state() -> AgentState:
    return AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            *(HumanMessage(content="x" * 1000) for _ in range(5)),
        ],
        halted=False,
    )


async def test_auto_compact_summary_message_carries_msg_type(monkeypatch: pytest.MonkeyPatch):
    """The auto-compact summary message must carry the same
    meiva_msg_type stamp the claim-node (force) compact path writes. Without it
    the timeline read side classifies the HumanMessage as a catch-all
    system_marker with source=null and the frontend renders the red
    UNRECOGNIZED SYSTEM_MARKER alarm."""
    state = _over_threshold_state()

    fake_llm = _fake_llm(_LONG_SUMMARY)
    result = await auto_compact_for_llm(state, _runtime_with_llm(fake_llm), _fake_config())
    assert result is not None

    reset = result["context_reset"]
    assert isinstance(reset, ContextReset)
    tail = reset.tail
    assert isinstance(tail[0], HumanMessage)
    kwargs = tail[0].additional_kwargs
    assert kwargs.get("meiva_msg_type") == "compact_summary"
    assert "meiva_created_at" in kwargs
