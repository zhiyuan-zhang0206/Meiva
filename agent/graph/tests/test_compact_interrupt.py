from __future__ import annotations

import asyncio
import os
import random
from collections import deque
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime
from langgraph.types import Command

from agent.graph._init_context import init_context_node
from agent.graph.claim.node import claim_node
from agent.graph.hooks.compact import auto_compact_will_fire, compact_reminder
from agent.graph.hooks.tests.scripted_model import HangingSummarizer, ScriptedModel
from agent.graph.interrupt.tests.native_owner import as_native_owner
from agent.graph.interrupt.tests.native_stops import ScriptedStops
from agent.graph.llm.node import llm_node
from agent.state import AgentState, CompactState, checkpoint_msgpack_allowlist
from base.agents.context import AgentIdentity, MeivaContext
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.lifecycle_text import interrupt_note
from base.agents.tests.langgraph_views import command_update, update_messages
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.config.tests.configuration import defaults, fixture_slices
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.publisher import AgentEventPublisher
from base.events.live.tests.live_capture import LiveEvents
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_mapping, object_of
from base.native_process.runtime_incarnation import StopKind
from base.native_process.turn_identity import HostedTurnResources
from base.packages.composer_commands import CommandCatalog
from base.packages.plugin_providers import build_model_catalog
from base.paths import meiva_home, resolve_meiva_home
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


# meiva:note
# The watcher polls on its production cadence here, so a cancel queued while the summary runs is
# noticed within one poll interval; these windows leave generous room for it.
_INTERRUPT_WINDOW_S = 15.0
_TID = 7


def _chat(row_id: int, tid: int, content: str) -> ClaimedInbound:
    return ClaimedInbound(id=row_id, agent_id=tid, content=content, kind="chat", source="user")


# meiva:note
# The lifecycle note a user's stop leaves in the inbox for the next claim.
def _interrupt_note(row_id: int, tid: int) -> ClaimedInbound:
    return ClaimedInbound(
        id=row_id,
        agent_id=tid,
        content=interrupt_note("user", with_message=False),
        kind="system_note",
        source="user",
        payload={"note_tag": "lifecycle_interrupt", "passive": True},
    )


def _runtime(
    model: object,
    *,
    hosted_resources: HostedTurnResources,
    event_publisher: AgentEventPublisher,
    database_gate: ProcessDbGate,
    inbox: Sequence[list[ClaimedInbound]] = (),
) -> Runtime[MeivaContext]:
    pending = deque(inbox)

    async def claim() -> list[ClaimedInbound]:
        return pending.popleft() if pending else []

    ctx = MeivaContext(
        meiva_home=resolve_meiva_home(),
        environ=os.environ,
        identity=AgentIdentity(agent_id=_TID, owns_loop=True),
        user_home=Path.home(),
        hosted_resources=hosted_resources,
        llm=cast(BaseChatModel, model),
        rng=seeded_rng(),
        event_publisher=event_publisher,
        agent=fixture_slices(
            {"auto_compact_fraction": 1e-6, "compact_reminder_fraction": 1e-6},
            default_reader=defaults(),
        ),
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=Clock.from_settings,
        commands=CommandCatalog.system(skills=list, home=meiva_home()),
    )
    owner = as_native_owner(ctx, resolve_meiva_home())
    return Runtime(context=replace(owner, claim_native_inbox=claim))


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("interrupt", {"halted": True}),
        ("restart", {"halted": True, "interrupted_by_restart": True}),
    ],
)
async def test_auto_compaction_cancels_at_llm_node_without_replacing_context(
    hosted_resources: HostedTurnResources,
    live_events: LiveEvents,
    database_gate: ProcessDbGate,
    kind: StopKind,
    expected: dict[str, bool],
) -> None:
    tid = _TID
    stops = ScriptedStops(tid)
    model = HangingSummarizer()
    state = AgentState(
        messages=[HumanMessage(content="uncompacted original work " * 30)],
        compact=CompactState(version=4),
        halted=False,
    )
    runtime = _runtime(
        model,
        hosted_resources=stops.bind(hosted_resources),
        event_publisher=live_events.publisher,
        database_gate=database_gate,
    )
    invocation = asyncio.create_task(
        llm_node(
            state,
            runtime,
            {"configurable": {"thread_id": str(tid)}},
            rng=_rng(),
        )
    )
    try:
        await asyncio.wait_for(model.started.wait(), timeout=_INTERRUPT_WINDOW_S)
        stops.queue(kind)
        result = await asyncio.wait_for(invocation, timeout=_INTERRUPT_WINDOW_S)
    finally:
        invocation.cancel()
        await asyncio.gather(invocation, return_exceptions=True)
    assert model.settled.is_set()
    assert result.goto == "claim"
    assert result.update == expected
    assert state.compact.version == 4
    assert state.context_reset.tail == []
    assert state.messages[0].content == "uncompacted original work " * 30
    compact_events = [
        event
        for event in map(object_mapping, await live_events.events())
        if str(event["role"]).startswith("compact_")
    ]
    assert [event["role"] for event in compact_events] == ["compact_started", "compact_finished"]
    assert compact_events[1]["status"] == "replaced"
    assert compact_events[0]["compact_id"] == compact_events[1]["compact_id"]


def _round_tripped(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    serde = JsonPlusSerializer(allowed_msgpack_modules=checkpoint_msgpack_allowlist())
    restored = object_of(serde.loads_typed, serde.dumps_typed(list(messages)))
    assert is_object_list(restored)
    round_tripped = [message for message in restored if isinstance(message, BaseMessage)]
    assert len(round_tripped) == len(restored)
    return round_tripped


def _apply[N](state: AgentState, command: Command[N]) -> AgentState:
    # meiva:note
    # Applies a node's update the way the graph's reducers do: messages append through
    # `add_messages`, every other key replaces. `Command.update` is typed loosely upstream.
    update = dict(command_update(command))
    if "messages" in update:
        update["messages"] = add_messages(list(state.messages), [*update_messages(update)])
    return state.model_copy(update=update)


@pytest.mark.parametrize("marker", ["compact_summary", "compact_request"])
async def test_compaction_returns_through_claim_then_generates_before_compacting_again(
    hosted_resources: HostedTurnResources,
    live_events: LiveEvents,
    marker: str,
    *,
    database_gate: ProcessDbGate,
) -> None:
    model = ScriptedModel(
        AIMessage(content="the retained summary is still above the ceiling " * 30),
        generation=AIMessageChunk(
            content="MEIVA_DISPLAY_TO_USER\nresumed ordinary work",
            response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
            usage_metadata={"input_tokens": 500, "output_tokens": 5, "total_tokens": 505},
        ),
    )
    tid = _TID
    config: RunnableConfig = {"configurable": {"thread_id": str(tid)}}
    runtime = _runtime(
        model,
        hosted_resources=hosted_resources,
        event_publisher=live_events.publisher,
        database_gate=database_gate,
        inbox=[[_interrupt_note(1, tid)], [_chat(2, tid, "continue")]],
    )
    state = AgentState(messages=[HumanMessage(content="old work " * 100)], halted=False)
    compacted = await llm_node(state, runtime, config, rng=_rng())
    assert compacted.goto == "init_context"
    state = _apply(state, compacted)
    state.context_reset.tail[0].additional_kwargs["meiva_msg_type"] = marker
    rebuilt = await init_context_node(state, runtime, config)
    assert rebuilt.goto == "claim"
    state = _apply(state, rebuilt)

    # meiva:note
    # A real checkpoint round trip and a cancel must preserve the exemption.
    state = state.model_copy(update={"messages": _round_tripped(state.messages)})
    catalog = build_model_catalog(home=meiva_home())
    assert not auto_compact_will_fire(state, runtime.context.require_agent(), catalog=catalog)
    # meiva:note
    # The stop lands as the watcher leaves it: the turn halted, and the stop's passive note waiting
    # in the inbox for the next claim.
    state = state.model_copy(update={"halted": True})
    cancelled = await claim_node(state, runtime, config)
    assert cancelled.goto == "claim"
    state = _apply(state, cancelled)
    assert state.halted
    assert not auto_compact_will_fire(state, runtime.context.require_agent(), catalog=catalog)

    resumed = await claim_node(state, runtime, config)
    assert resumed.goto == "before_turn"
    state = _apply(state, resumed)
    assert not auto_compact_will_fire(state, runtime.context.require_agent(), catalog=catalog)
    assert await compact_reminder(state, runtime, config) is None
    generated = await llm_node(state, runtime, config, rng=_rng())
    assert generated.goto == "claim"
    state = _apply(state, generated)
    assert state.messages[-1].content == "MEIVA_DISPLAY_TO_USER\nresumed ordinary work"
    assert state.compact.version == 1
    # meiva:note
    # A committed ordinary result re-arms the threshold.
    assert auto_compact_will_fire(state, runtime.context.require_agent(), catalog=catalog)
