from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage

from agent.graph.claim.node import BEFORE_TURN, END, claim_node
from agent.graph.hooks.compact import (
    COMPACTION_INSTRUCTION,
    compose_summary_message,
    generate_summary,
)
from agent.hooks import Hook
from agent.messages import InboundTimes, inbound_message
from agent.state import AgentState, CompactState, ContextReset
from agent.tests.test_compact import (
    COMPACT_SECTIONS,
    LONG_SUMMARY,
    compact_slices,
    compact_summary_row,
    compact_tail,
    fake_config,
    make_config,
    make_fake_llm,
    make_runtime,
    owning_inbox,
    reminder_state,
    runtime_with_llm,
)
from agent.tests.test_compact import meiva_compact_loaded as meiva_compact_loaded
from base.agents.context import MeivaContext
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.tests.langgraph_views import command_update
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.tests.configuration import defaults, fixture_slices
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.tests.live_capture import LiveEvents
from base.host.boundary.json_values import is_object_list
from base.log.tests.log_records import LogRecords
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import EMPTY
from base.paths import meiva_home, resolve_meiva_home

ENVIRON = dict(os.environ)
_TID = 7

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


async def test_compact_reminder_fires_in_band(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
    database_gate: ProcessDbGate,
):
    from agent.graph.hooks import compact as _p

    state_cls, wrap_fn = meiva_compact_loaded
    slices = compact_slices(
        compact_reminder_tokens=1, auto_compact_tokens=1_000_000, timestamps_enabled=False
    )
    result = await wrap_fn(
        reminder_state(state_cls),
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
        fake_config(),
    )

    assert result is not None
    written = result["messages"]
    assert is_object_list(written)
    note = written[0]
    assert isinstance(note, HumanMessage)
    assert note.additional_kwargs["meiva_msg_type"] == "system_note"
    assert note.additional_kwargs["meiva_note_tag"] == "compact_reminder"
    assert note.text.startswith(f"<system_note>\n{_p.COMPACT_REMINDER_NOTE}")
    compact = result["compact"]
    assert isinstance(compact, CompactState)
    assert compact.reminder_shown is True
    assert compact.version == 0


async def test_compact_reminder_silent_below_threshold(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
    database_gate: ProcessDbGate,
):
    state_cls, wrap_fn = meiva_compact_loaded
    slices = compact_slices(compact_reminder_tokens=400_000, auto_compact_tokens=800_000)
    result = await wrap_fn(
        reminder_state(state_cls),
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is None


async def test_compact_reminder_yields_to_force_above_ceiling(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
    database_gate: ProcessDbGate,
):
    state_cls, wrap_fn = meiva_compact_loaded
    slices = compact_slices(compact_reminder_tokens=0, auto_compact_tokens=1)
    result = await wrap_fn(
        reminder_state(state_cls),
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), database_gate=database_gate, slices=slices),
        fake_config(),
    )

    assert result is None


async def test_compact_reminder_once_per_window(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
    database_gate: ProcessDbGate,
):
    state_cls, wrap_fn = meiva_compact_loaded
    slices = compact_slices(compact_reminder_tokens=1, auto_compact_tokens=1_000_000)
    state = reminder_state(state_cls, version=0, shown=True, seen=0)
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is None


async def test_compact_reminder_rearms_after_compaction(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
    database_gate: ProcessDbGate,
):
    state_cls, wrap_fn = meiva_compact_loaded
    slices = compact_slices(compact_reminder_tokens=1, auto_compact_tokens=1_000_000)
    state = reminder_state(state_cls, version=1, shown=True, seen=0)
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
        fake_config(),
    )

    assert result is not None
    compact = result["compact"]
    assert isinstance(compact, CompactState)
    assert compact.reminder_shown is True
    assert compact.reminder_seen_version == 1


async def test_compact_reminder_is_not_starved_by_agent_inbounds(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
    database_gate: ProcessDbGate,
):
    state_cls, wrap_fn = meiva_compact_loaded
    slices = compact_slices(compact_reminder_tokens=1, auto_compact_tokens=1_000_000)
    msgs = [
        SystemMessage(content="<sys>"),
        *(HumanMessage(content="x" * 1000) for _ in range(5)),
        inbound_message(
            content="ping",
            source="agent:5",
            inbound_id=1,
            body_start=0,
            times=InboundTimes(arrived_at=None, picked_up_at=_PICKED_UP_AT),
        ),
    ]
    state = reminder_state(state_cls, messages=msgs)
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is not None
    written = result["messages"]
    assert is_object_list(written)
    note = written[0]
    assert isinstance(note, HumanMessage)
    assert "meiva.self.compact(summary)" in note.text


async def test_compact_reminder_silent_when_no_conversation(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
    database_gate: ProcessDbGate,
):
    state_cls, wrap_fn = meiva_compact_loaded
    slices = compact_slices(compact_reminder_tokens=1, auto_compact_tokens=1_000_000)
    state = reminder_state(state_cls, messages=[SystemMessage(content="x" * 100_000)])
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), database_gate=database_gate, slices=slices),
        fake_config(),
    )
    assert result is None


async def test_compact_contract_reaches_request_without_resident_self(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
) -> None:
    from agent.preparation.prompt.system_prompt import build_system_prompt
    from meiva.self import compact

    contract = compact.__doc__
    assert contract is not None
    for section in COMPACT_SECTIONS:
        assert section in contract, f"section {section!r} missing from the compact contract"

    system_prompt = build_system_prompt(
        EMPTY,
        fixture_slices(
            default_reader=defaults(agent__sdk_expand_in_system_prompt=["shell", "files", "agents"])
        ),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert "## meiva.self\n" not in system_prompt
    head = SystemMessage(content=system_prompt)
    llm = make_fake_llm()
    await generate_summary(
        [head, HumanMessage(content="Keep my work")],
        llm,
        fixture_slices(
            default_reader=defaults(agent__sdk_expand_in_system_prompt=["shell", "files", "agents"])
        ),
        agent_id=228,
        catalog=build_model_catalog(home=meiva_home()),
        now=Clock.from_settings().now,
        inputs=TimestampPolicy.off(),
    )
    [request] = llm.requests
    assert request[0] is head
    from inspect import cleandoc

    assert request[-1].text.startswith(f"<system_note>\n{COMPACTION_INSTRUCTION}")
    assert cleandoc(contract) in request[-1].text
    for section in COMPACT_SECTIONS:
        assert section in request[-1].text, f"section {section!r} missing from compaction request"


async def test_compact_summary_preserves_agent_continuity(
    *,
    database_gate: ProcessDbGate,
):
    tid = _TID
    summary = [compact_summary_row(tid, "summary after compact")]

    sys_msg = SystemMessage(content="<test sys prompt>")
    initial_msgs: list[AnyMessage] = [
        sys_msg,
        *(HumanMessage(content=f"history-{i}") for i in range(8)),
    ]
    state = AgentState(messages=initial_msgs)

    cmd = await claim_node(
        state, make_runtime(summary, database_gate=database_gate), make_config(tid)
    )
    assert cmd.goto == "init_context"
    update = command_update(cmd)
    reset = update["context_reset"]
    assert isinstance(reset, ContextReset)
    resume = reset.resume
    assert resume == BEFORE_TURN, (
        f"after compact should continue conversation (resume=BEFORE_TURN), actual {resume}"
    )


async def test_compact_summary_replaces_whole_history_no_tail(
    *,
    database_gate: ProcessDbGate,
):
    tid = _TID
    sys_msg = SystemMessage(content="<test sys prompt>")
    initial_msgs: list[AnyMessage] = [
        sys_msg,
        *(HumanMessage(content=f"history-{i}") for i in range(8)),
    ]
    state = AgentState(messages=initial_msgs)

    summary = [compact_summary_row(tid, "the whole memory")]
    cmd = await claim_node(
        state,
        make_runtime(summary, database_gate=database_gate, timestamps_enabled=False),
        make_config(tid),
    )

    tail = compact_tail(cmd.update)
    assert [m.content for m in tail] == [
        compose_summary_message("the whole memory", inputs=TimestampPolicy.off())
    ]
    assert cmd.goto == "init_context"


@pytest.mark.parametrize("reminded", [False, True])
async def test_compact_summary_emits_compact_done(
    reminded: bool,
    loguru_records: LogRecords,
    live_events: LiveEvents,
    *,
    database_gate: ProcessDbGate,
):
    tid = _TID
    summary = [compact_summary_row(tid, "summary after compact")]
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            *(HumanMessage(content=f"history-{i}") for i in range(4)),
        ],
        compact=CompactState(reminder_shown=reminded),
    )
    ctx = MeivaContext(
        meiva_home=resolve_meiva_home(),
        user_home=Path.home(),
        llm=AsyncMock(),
        event_publisher=live_events.publisher,
        agent=fixture_slices(default_reader=defaults()),
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=Clock.from_settings,
    )
    runtime = owning_inbox(ctx, summary)

    await claim_node(state, runtime, make_config(tid))

    emitted = await live_events.payloads()
    assert any('"compact_done"' in e for e in emitted), f"no CompactDone emitted; saw {emitted}"
    [monitoring] = loguru_records.extras(event="compaction_completed")
    assert monitoring | {"msg": None} == {
        "agent_id": tid,
        "compact_kind": "compact_summary",
        "reminder_shown": reminded,
        "compactions": 1,
        "history_chars": len("history-0") * 4,
        "summary_chars": len("summary after compact"),
        "summary_history_ratio": pytest.approx(
            len("summary after compact") / (len("history-0") * 4)
        ),
        "event": "compaction_completed",
        "msg": None,
    }


async def test_consecutive_compacts_both_processed(
    *,
    database_gate: ProcessDbGate,
):
    tid = _TID
    sys_msg = SystemMessage(content="<test sys prompt>")

    summary = [compact_summary_row(tid, "first compact summary")]
    initial_msgs: list[AnyMessage] = [
        sys_msg,
        *(HumanMessage(content=f"gen1-msg-{i}") for i in range(8)),
    ]
    state = AgentState(messages=initial_msgs)

    cmd1 = await claim_node(
        state,
        make_runtime(summary, database_gate=database_gate, timestamps_enabled=False),
        make_config(tid),
    )
    tail1 = compact_tail(cmd1.update)
    assert tail1[0].content == compose_summary_message(
        "first compact summary", inputs=TimestampPolicy.off()
    )

    compacted_state = AgentState(messages=[sys_msg, HumanMessage(content="first compact summary")])
    summary = [compact_summary_row(tid, "second compact summary")]
    cmd2 = await claim_node(
        compacted_state,
        make_runtime(summary, database_gate=database_gate, timestamps_enabled=False),
        make_config(tid),
    )
    tail2 = compact_tail(cmd2.update)
    assert [m.content for m in tail2] == [
        compose_summary_message("second compact summary", inputs=TimestampPolicy.off())
    ]
    update = command_update(cmd2)
    reset = update["context_reset"]
    assert isinstance(reset, ContextReset)
    assert reset.resume != END


async def test_compact_with_empty_state_injects_system_message_and_summary(
    *,
    database_gate: ProcessDbGate,
):
    tid = _TID
    summary = [compact_summary_row(tid, "compact before any chat")]

    state = AgentState()

    cmd = await claim_node(
        state,
        make_runtime(summary, database_gate=database_gate, timestamps_enabled=False),
        make_config(tid),
    )

    tail = compact_tail(cmd.update)
    assert [m.content for m in tail] == [
        compose_summary_message("compact before any chat", inputs=TimestampPolicy.off())
    ]
    assert cmd.goto == "init_context"


async def test_compact_with_super_long_summary_in_claim(
    *,
    database_gate: ProcessDbGate,
):
    tid = _TID
    long_summary = "LONG_" * 10_000

    sys_msg = SystemMessage(content="<test sys prompt>")
    initial_msgs: list[AnyMessage] = [
        sys_msg,
        *(HumanMessage(content=f"m{i}") for i in range(6)),
    ]
    state = AgentState(messages=initial_msgs)

    summary = [compact_summary_row(tid, long_summary)]
    cmd = await claim_node(
        state,
        make_runtime(summary, database_gate=database_gate, timestamps_enabled=False),
        make_config(tid),
    )

    tail = compact_tail(cmd.update)
    assert tail[0].content == compose_summary_message(long_summary, inputs=TimestampPolicy.off())
    assert len(tail[0].content) == len(
        compose_summary_message(long_summary, inputs=TimestampPolicy.off())
    )
    assert long_summary in tail[0].content
