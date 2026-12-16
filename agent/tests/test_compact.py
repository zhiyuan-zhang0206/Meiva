from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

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

from agent.graph.hooks.compact import (
    COMPACT_MAX_ATTEMPTS,
    CompactionFailedError,
    auto_compact_for_llm,
    compose_summary_message,
)
from agent.graph.interrupt.tests.native_owner import as_native_owner
from agent.hooks import Hook
from agent.state import AgentState, CompactState, ContextReset
from agent.tests.scripted_model import ScriptedChatModel
from base.agents.context import AgentIdentity, MeivaContext
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.config.tests.configuration import defaults, fixture_slices
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.publisher import AgentEventPublisher
from base.events.live.tests.live_capture import LiveEvents
from base.host.boundary.json_values import is_object_list
from base.host.env.agent_slices import AgentSlices
from base.log.tests.log_records import LogRecords
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import EMPTY
from base.paths import meiva_home, resolve_meiva_home


def pinned_slices(
    pins: Mapping[str, object] | None = None, *, timestamps_enabled: bool | None = None
) -> AgentSlices:
    return fixture_slices(
        pins,
        default_reader=(
            defaults()
            if timestamps_enabled is None
            else defaults(general__message_timestamps=timestamps_enabled)
        ),
    )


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


def compact_slices(
    *,
    timestamps_enabled: bool | None = None,
    auto_compact_tokens: int = 800_000,
    compact_reminder_tokens: int = 600_000,
) -> AgentSlices:
    model = pinned_slices().brain.llm_model
    window = build_model_catalog(home=meiva_home()).models[model].context_window
    assert window is not None
    return pinned_slices(
        {
            "auto_compact_fraction": auto_compact_tokens / window,
            "compact_reminder_fraction": compact_reminder_tokens / window,
            "auto_compact_ceiling_tokens": 0,
        },
        timestamps_enabled=timestamps_enabled,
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
    database_gate: ProcessDbGate,
    *,
    slices: AgentSlices,
    event_publisher: AgentEventPublisher | None = None,
) -> Runtime[MeivaContext]:
    ctx = MeivaContext(
        meiva_home=resolve_meiva_home(),
        user_home=Path.home(),
        llm=llm,
        event_publisher=event_publisher if event_publisher is not None else MagicMock(),
        agent=slices,
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=Clock.from_settings,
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


async def test_auto_compact_triggers_on_real_input_tokens_not_chars(database_gate: ProcessDbGate):
    slices = compact_slices(auto_compact_tokens=200_000)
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
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is not None


async def test_auto_compact_skips_when_input_tokens_below_ceiling_despite_chars(
    database_gate: ProcessDbGate,
):
    slices = compact_slices(auto_compact_tokens=200_000)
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
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is None


async def test_auto_compact_falls_back_to_chars_before_first_call(database_gate: ProcessDbGate):
    slices = compact_slices(auto_compact_tokens=100)
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            HumanMessage(content="x" * 4000),
        ],
        halted=False,
    )
    result = await auto_compact_for_llm(
        state,
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is not None


async def test_auto_compact_hook_returns_none_when_under_threshold(database_gate: ProcessDbGate):
    slices = compact_slices(auto_compact_tokens=1_000_000)
    state = AgentState(messages=[HumanMessage(content="hi" * 100)], halted=False)
    result = await auto_compact_for_llm(
        state,
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is None


async def test_auto_compact_hook_clears_history_and_parks_summary(
    loguru_records: LogRecords,
    database_gate: ProcessDbGate,
):
    slices = compact_slices(auto_compact_tokens=1, timestamps_enabled=False)
    state = _over_threshold_state()

    fake_llm = make_fake_llm(LONG_SUMMARY)
    result = await auto_compact_for_llm(
        state, runtime_with_llm(fake_llm, database_gate=database_gate, slices=slices), fake_config()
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
        "agent_id": 1,
        "compact_kind": "auto",
        "reminder_shown": False,
        "compactions": 1,
        "history_chars": 5000,
        "summary_chars": len(LONG_SUMMARY),
        "summary_history_ratio": pytest.approx(len(LONG_SUMMARY) / 5000),
        "event": "compaction_completed",
        "msg": None,
    }


async def test_auto_compact_hook_skips_when_no_conversation(database_gate: ProcessDbGate):
    slices = compact_slices(auto_compact_tokens=1)
    state = AgentState(messages=[SystemMessage(content="x" * 100)], halted=False)

    llm = make_fake_llm()
    result = await auto_compact_for_llm(
        state, runtime_with_llm(llm, database_gate=database_gate, slices=slices), fake_config()
    )
    assert result is None
    assert llm.requests == []


async def test_auto_compact_hook_raises_when_summary_empty_every_attempt(
    database_gate: ProcessDbGate,
):
    slices = compact_slices(auto_compact_tokens=1)
    llm = make_fake_llm(summary_text="")
    state = _over_threshold_state()

    with pytest.raises(CompactionFailedError, match="no usable summary across"):
        await auto_compact_for_llm(
            state, runtime_with_llm(llm, database_gate=database_gate, slices=slices), fake_config()
        )
    assert len(llm.requests) == COMPACT_MAX_ATTEMPTS


async def test_auto_compact_hook_raises_when_summary_short_every_attempt(
    database_gate: ProcessDbGate, live_events: LiveEvents
):
    slices = compact_slices(auto_compact_tokens=1)
    llm = make_fake_llm("too short")
    state = _over_threshold_state()

    with pytest.raises(CompactionFailedError, match="no usable summary across"):
        await auto_compact_for_llm(
            state,
            runtime_with_llm(
                llm,
                database_gate=database_gate,
                slices=slices,
                event_publisher=live_events.publisher,
            ),
            fake_config(),
        )

    assert len(llm.requests) == COMPACT_MAX_ATTEMPTS
    events = await live_events.events()
    assert [e["role"] for e in events] == ["compact_started", "compact_finished"]
    assert events[1]["status"] == "failure"
    assert events[0]["compact_id"] == events[1]["compact_id"]


async def test_auto_compact_hook_retries_short_then_accepts_long(database_gate: ProcessDbGate):
    slices = compact_slices(auto_compact_tokens=1, timestamps_enabled=False)
    llm = _fake_llm_seq("too short", LONG_SUMMARY)
    state = _over_threshold_state()

    result = await auto_compact_for_llm(
        state, runtime_with_llm(llm, database_gate=database_gate, slices=slices), fake_config()
    )

    assert result is not None
    assert len(llm.requests) == 2
    assert context_reset_of(result).tail[0].content == compose_summary_message(
        LONG_SUMMARY, inputs=TimestampPolicy.off()
    )


async def test_auto_compact_hook_emits_compact_done_on_success(
    database_gate: ProcessDbGate, live_events: LiveEvents
):
    slices = compact_slices(auto_compact_tokens=1)
    llm = make_fake_llm(LONG_SUMMARY)
    state = _over_threshold_state()

    result = await auto_compact_for_llm(
        state,
        runtime_with_llm(
            llm, database_gate=database_gate, slices=slices, event_publisher=live_events.publisher
        ),
        fake_config(),
    )

    assert result is not None
    events = await live_events.events()
    assert [e["role"] for e in events] == [
        "compact_started",
        "compact_done",
        "compact_finished",
    ]
    started, finished = events[0], events[2]
    assert started["mode"] == "auto"
    assert finished["status"] == "success"
    assert started["compact_id"] == finished["compact_id"]
    assert started["started_at"] and finished["finished_at"]
    tail = context_reset_of(result).tail
    assert tail[0].additional_kwargs["meiva_compact_id"] == started["compact_id"]


@pytest.fixture
def meiva_compact_loaded() -> tuple[type[AgentState], Hook]:
    from agent.graph.hooks.compact import compact_reminder
    from agent.state import build_agent_state

    return build_agent_state(EMPTY), compact_reminder


async def test_compact_reminder_passthrough_none(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
    database_gate: ProcessDbGate,
):
    state_cls, wrap_fn = meiva_compact_loaded

    slices = compact_slices(auto_compact_tokens=1_000_000)
    state = state_cls(
        messages=[HumanMessage(content="hi")],
        halted=False,
        compact=CompactState(version=0),
    )
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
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
    database_gate: ProcessDbGate,
):
    state_cls, _ = meiva_compact_loaded
    wrap_fn = auto_compact_for_llm

    slices = compact_slices(auto_compact_tokens=1)
    state = state_cls(
        messages=_over_threshold_messages(), halted=False, compact=CompactState(version=0)
    )
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is not None
    compact = result["compact"]
    assert isinstance(compact, CompactState)
    assert compact.version == 1
    assert "messages" in result


async def test_compact_reminder_increments_from_existing(
    meiva_compact_loaded: tuple[type[AgentState], object],
    database_gate: ProcessDbGate,
):
    state_cls, _ = meiva_compact_loaded
    wrap_fn = auto_compact_for_llm

    slices = compact_slices(auto_compact_tokens=1)
    state = state_cls(
        messages=_over_threshold_messages(), halted=False, compact=CompactState(version=5)
    )
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), database_gate=database_gate, slices=slices),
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


def compact_summary_row(tid: int, content: str, row_id: int = 1) -> ClaimedInbound:
    return ClaimedInbound(
        id=row_id, agent_id=tid, content=content, kind="compact_summary", source="system"
    )


# meiva:note
# A hosted owner's runtime whose inbox hands over `batch` on the first claim and is empty after.
def owning_inbox(ctx: MeivaContext, batch: list[ClaimedInbound]) -> Runtime[MeivaContext]:
    pending = deque([batch])

    async def claim() -> list[ClaimedInbound]:
        return pending.popleft() if pending else []

    ctx = replace(
        ctx, identity=ctx.identity or AgentIdentity(agent_id=batch[0].agent_id, owns_loop=True)
    )
    owner = as_native_owner(ctx, resolve_meiva_home())
    return Runtime(context=replace(owner, claim_native_inbox=claim))


def make_runtime(
    inbox: list[ClaimedInbound] | None = None,
    llm: BaseChatModel | None = None,
    *,
    timestamps_enabled: bool | None = None,
    database_gate: ProcessDbGate,
) -> Runtime[MeivaContext]:
    if llm is None:
        llm = AsyncMock()
    ctx = MeivaContext(
        meiva_home=resolve_meiva_home(),
        user_home=Path.home(),
        llm=llm,
        event_publisher=MagicMock(),
        agent=pinned_slices(timestamps_enabled=timestamps_enabled),
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=Clock.from_settings,
    )
    if inbox:
        return owning_inbox(ctx, inbox)
    return Runtime(context=ctx)


def make_config(tid: int) -> RunnableConfig:
    return {"configurable": {"thread_id": str(tid)}}
