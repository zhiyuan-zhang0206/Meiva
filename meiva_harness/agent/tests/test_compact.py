from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
)
from langchain_core.messages.modifier import RemoveMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime

from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_list
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home, resolve_meiva_home
from meiva.support.context import AgentIdentity, MeivaContext
from meiva.support.context.extensions import EMPTY
from meiva.support.context.tests.agents import agent_uuid, fixture_identity
from meiva_harness.agent.graph.hooks.compact import (
    COMPACT_MAX_ATTEMPTS,
    CompactionFailedError,
    auto_compact_for_llm,
    compose_summary_message,
)
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_host import as_meiva_harness_host
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.state import AgentState, CompactState, ContextReset
from meiva_harness.agent.tests.scripted_model import ScriptedChatModel
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning


def pinned_slices(
    pins: Mapping[str, object] | None = None, *, timestamps_enabled: bool | None = None
) -> AgentSlices:
    changes: dict[str, object] = {"agent__history_dump_enabled": False}
    if timestamps_enabled is not None:
        changes["general__message_timestamps"] = timestamps_enabled
    return fixture_slices(pins, default_reader=defaults(**changes))


def context_reset_of(update: Mapping[str, object]) -> ContextReset:
    reset = update["context_reset"]
    assert isinstance(reset, ContextReset)
    return reset


def compact_tail(update: Mapping[str, object] | None) -> list[AnyMessage]:
    assert update is not None
    msgs = update["messages"]
    assert is_object_list(msgs)
    assert len(msgs) == 1, f"expected the sentinel alone, got {len(msgs)} messages"
    assert isinstance(msgs[0], RemoveMessage)
    assert msgs[0].id == REMOVE_ALL_MESSAGES
    reset = update["context_reset"]
    assert isinstance(reset, ContextReset)
    return reset.tail


@dataclass(frozen=True)
class CompactSetup:
    slices: AgentSlices
    catalog: ModelCatalog


def compact_setup(
    *,
    timestamps_enabled: bool | None = None,
    auto_compact_tokens: int = 800_000,
    compact_reminder_tokens: int = 600_000,
) -> CompactSetup:
    slices = pinned_slices(timestamps_enabled=timestamps_enabled)
    catalog = build_model_catalog(home=meiva_home())
    window = catalog.models[slices.brain.llm_model].context_window
    assert window is not None
    return CompactSetup(
        slices,
        with_compact_tuning(
            catalog, hard=auto_compact_tokens / window, soft=compact_reminder_tokens / window
        ),
    )


def make_fake_llm(
    summary_text: str = "fake summary", *, response: AIMessage | None = None
) -> ScriptedChatModel:
    return ScriptedChatModel(
        replies=[response if response is not None else AIMessage(content=summary_text)]
    )


LONG_SUMMARY = "## Requests\nfollow the template. " * 60


def _fake_llm_seq(*summaries: str) -> ScriptedChatModel:
    return ScriptedChatModel(replies=[AIMessage(content=s) for s in summaries])


def runtime_with_llm(
    llm: BaseChatModel,
    *,
    setup: CompactSetup,
) -> Runtime[MeivaContext]:
    ctx = MeivaContext(
        identity=fixture_identity(1),
        meiva_home=resolve_meiva_home(),
        user_home=Path.home(),
        llm=llm,
        agent=setup.slices,
        catalog=setup.catalog,
        clock_factory=system_clock,
    )
    return Runtime(context=ctx)


def fake_config() -> RunnableConfig:
    return {"configurable": {"thread_id": "1"}}


def _over_threshold_state() -> AgentState:
    return AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            *(HumanMessage(content="x" * 1000) for _ in range(5)),
        ],
        halted=False,
    )


async def test_auto_compact_triggers_on_real_input_tokens_not_chars():
    setup = compact_setup(auto_compact_tokens=200_000)
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            HumanMessage(content="hi"),
            AIMessage(
                content="ok",
                usage_metadata={
                    "input_tokens": 300_000,
                    "output_tokens": 5,
                    "total_tokens": 300_005,
                },
            ),
            HumanMessage(content="more"),
        ],
        halted=False,
    )
    result = await auto_compact_for_llm(
        state,
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), setup=setup),
        fake_config(),
    )
    assert result is not None


async def test_auto_compact_skips_when_input_tokens_below_ceiling_despite_chars():
    setup = compact_setup(auto_compact_tokens=200_000)
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            *(HumanMessage(content="x" * 100_000) for _ in range(20)),
            AIMessage(
                content="ok",
                usage_metadata={"input_tokens": 50_000, "output_tokens": 5, "total_tokens": 50_005},
            ),
        ],
        halted=False,
    )
    result = await auto_compact_for_llm(
        state,
        runtime_with_llm(make_fake_llm(), setup=setup),
        fake_config(),
    )
    assert result is None


async def test_auto_compact_falls_back_to_chars_before_first_call():
    setup = compact_setup(auto_compact_tokens=100)
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            HumanMessage(content="x" * 4000),
        ],
        halted=False,
    )
    result = await auto_compact_for_llm(
        state,
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), setup=setup),
        fake_config(),
    )
    assert result is not None


async def test_auto_compact_hook_returns_none_when_under_threshold():
    setup = compact_setup(auto_compact_tokens=1_000_000)
    state = AgentState(messages=[HumanMessage(content="hi" * 100)], halted=False)
    result = await auto_compact_for_llm(
        state,
        runtime_with_llm(make_fake_llm(), setup=setup),
        fake_config(),
    )
    assert result is None


async def test_auto_compact_hook_clears_history_and_parks_summary(
    loguru_records: LogRecords,
):
    setup = compact_setup(auto_compact_tokens=1, timestamps_enabled=False)
    state = _over_threshold_state()

    fake_llm = make_fake_llm(LONG_SUMMARY)
    result = await auto_compact_for_llm(
        state, runtime_with_llm(fake_llm, setup=setup), fake_config()
    )

    assert result is not None
    assert len(fake_llm.requests) == 1
    new_msgs = result["messages"]
    assert is_object_list(new_msgs)
    assert len(new_msgs) == 1
    assert isinstance(new_msgs[0], RemoveMessage)
    assert new_msgs[0].id == REMOVE_ALL_MESSAGES

    reset = context_reset_of(result)
    assert [m.content for m in reset.tail] == [
        compose_summary_message(LONG_SUMMARY, inputs=TimestampPolicy.off())
    ]
    assert isinstance(reset.tail[0], HumanMessage)
    assert reset.resume == "claim"
    assert result["goto"] == "init_context"
    [monitoring] = loguru_records.extras(event="compaction_completed")
    assert monitoring | {"msg": None} == {
        "agent_id": agent_uuid(1),
        "compact_kind": "auto",
        "reminder_shown": False,
        "compactions": 1,
        "history_chars": 5000,
        "summary_chars": len(LONG_SUMMARY),
        "summary_history_ratio": pytest.approx(len(LONG_SUMMARY) / 5000),
        "event": "compaction_completed",
        "msg": None,
    }


async def test_auto_compact_hook_skips_when_no_conversation():
    setup = compact_setup(auto_compact_tokens=1)
    state = AgentState(messages=[SystemMessage(content="x" * 100)], halted=False)

    llm = make_fake_llm()
    result = await auto_compact_for_llm(state, runtime_with_llm(llm, setup=setup), fake_config())
    assert result is None
    assert llm.requests == []


async def test_auto_compact_hook_raises_when_summary_empty_every_attempt():
    setup = compact_setup(auto_compact_tokens=1)
    llm = make_fake_llm(summary_text="")
    state = _over_threshold_state()

    with pytest.raises(CompactionFailedError, match="no usable summary across"):
        await auto_compact_for_llm(state, runtime_with_llm(llm, setup=setup), fake_config())
    assert len(llm.requests) == COMPACT_MAX_ATTEMPTS


async def test_auto_compact_hook_raises_when_summary_short_every_attempt():
    setup = compact_setup(auto_compact_tokens=1)
    llm = make_fake_llm("too short")
    state = _over_threshold_state()

    with pytest.raises(CompactionFailedError, match="no usable summary across"):
        await auto_compact_for_llm(state, runtime_with_llm(llm, setup=setup), fake_config())

    assert len(llm.requests) == COMPACT_MAX_ATTEMPTS


async def test_auto_compact_hook_retries_short_then_accepts_long():
    setup = compact_setup(auto_compact_tokens=1, timestamps_enabled=False)
    llm = _fake_llm_seq("too short", LONG_SUMMARY)
    state = _over_threshold_state()

    result = await auto_compact_for_llm(state, runtime_with_llm(llm, setup=setup), fake_config())

    assert result is not None
    assert len(llm.requests) == 2
    assert context_reset_of(result).tail[0].content == compose_summary_message(
        LONG_SUMMARY, inputs=TimestampPolicy.off()
    )


@pytest.fixture
def meiva_compact_loaded() -> tuple[type[AgentState], Hook]:
    from meiva_harness.agent.graph.hooks.compact import compact_reminder
    from meiva_harness.agent.state import build_agent_state

    return build_agent_state(EMPTY), compact_reminder


async def test_compact_reminder_passthrough_none(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
):
    state_cls, wrap_fn = meiva_compact_loaded

    setup = compact_setup(auto_compact_tokens=1_000_000)
    state = state_cls(
        messages=[HumanMessage(content="hi")],
        halted=False,
        compact=CompactState(version=0),
    )
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), setup=setup),
        fake_config(),
    )
    assert result is None


def _over_threshold_messages() -> list[AnyMessage]:
    return [
        SystemMessage(content="<sys>"),
        *(HumanMessage(content="x" * 1000) for _ in range(5)),
    ]


async def test_compact_reminder_zero_to_one(
    meiva_compact_loaded: tuple[type[AgentState], object],
):
    state_cls, _ = meiva_compact_loaded
    wrap_fn = auto_compact_for_llm

    setup = compact_setup(auto_compact_tokens=1)
    state = state_cls(
        messages=_over_threshold_messages(), halted=False, compact=CompactState(version=0)
    )
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), setup=setup),
        fake_config(),
    )
    assert result is not None
    compact = result["compact"]
    assert isinstance(compact, CompactState)
    assert compact.version == 1
    assert "messages" in result


async def test_compact_reminder_increments_from_existing(
    meiva_compact_loaded: tuple[type[AgentState], object],
):
    state_cls, _ = meiva_compact_loaded
    wrap_fn = auto_compact_for_llm

    setup = compact_setup(auto_compact_tokens=1)
    state = state_cls(
        messages=_over_threshold_messages(), halted=False, compact=CompactState(version=5)
    )
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), setup=setup),
        fake_config(),
    )
    assert result is not None
    compact = result["compact"]
    assert isinstance(compact, CompactState)
    assert compact.version == 6


def reminder_state(
    state_cls: type[AgentState],
    *,
    version: int = 0,
    shown: bool = False,
    seen: int = 0,
    messages: Sequence[AnyMessage] | None = None,
) -> AgentState:
    return state_cls(
        messages=_over_threshold_messages() if messages is None else list(messages),
        halted=False,
        compact=CompactState(version=version, reminder_shown=shown, reminder_seen_version=seen),
    )


COMPACT_SECTIONS = (
    "Requests",
    "Progress",
    "In flight",
    "Dead ends",
    "Pitfalls",
    "Verbatim tail",
)


# meiva:note
# A Meiva Harness host's runtime whose inbox hands over `batch` on the first claim and is empty after.
def owning_inbox(ctx: MeivaContext, batch: list[ClaimedInbound]) -> Runtime[MeivaContext]:
    pending = deque([batch])

    async def claim(*, ending: bool) -> list[ClaimedInbound]:
        del ending
        return pending.popleft() if pending else []

    ctx = replace(ctx, identity=ctx.identity or AgentIdentity(batch[0].agent_id, owns_loop=True))
    host_ctx = as_meiva_harness_host(ctx, resolve_meiva_home())
    return Runtime(context=replace(host_ctx, claim_meiva_harness_inbox=claim))


def make_runtime(
    inbox: list[ClaimedInbound] | None = None,
    llm: BaseChatModel | None = None,
    *,
    timestamps_enabled: bool | None = None,
) -> Runtime[MeivaContext]:
    if llm is None:
        llm = AsyncMock()
    ctx = MeivaContext(
        identity=fixture_identity(1),
        meiva_home=resolve_meiva_home(),
        user_home=Path.home(),
        llm=llm,
        agent=pinned_slices(timestamps_enabled=timestamps_enabled),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
    )
    if inbox:
        return owning_inbox(ctx, inbox)
    return Runtime(context=ctx)


def make_config(tid: int) -> RunnableConfig:
    return {"configurable": {"thread_id": str(tid)}}
