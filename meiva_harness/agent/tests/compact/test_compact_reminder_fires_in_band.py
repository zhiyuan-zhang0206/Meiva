from __future__ import annotations

from datetime import UTC, datetime

from langchain_core.messages import HumanMessage, SystemMessage

from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.host.boundary.json_values import is_object_list
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.messages import InboundTimes, inbound_message
from meiva_harness.agent.state import AgentState, CompactState
from meiva_harness.agent.tests.test_compact import (
    LONG_SUMMARY,
    compact_setup,
    fake_config,
    make_fake_llm,
    reminder_state,
    runtime_with_llm,
)
from meiva_harness.agent.tests.test_compact import meiva_compact_loaded as meiva_compact_loaded

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


async def test_compact_reminder_fires_in_band(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
):
    from meiva_harness.agent.graph.hooks import compact as _p

    state_cls, wrap_fn = meiva_compact_loaded
    setup = compact_setup(
        compact_reminder_tokens=1, auto_compact_tokens=1_000_000, timestamps_enabled=False
    )
    result = await wrap_fn(
        reminder_state(state_cls),
        runtime_with_llm(make_fake_llm(), setup=setup),
        fake_config(),
    )

    assert result is not None
    written = result["messages"]
    assert is_object_list(written)
    note = written[0]
    assert isinstance(note, HumanMessage)
    assert note.additional_kwargs["meiva_msg_type"] == "system_note"
    assert note.additional_kwargs["meiva_note_tag"] == "compact_reminder"
    assert note.text.startswith(
        f"<harness-reminder>\nCompact reminder:\n\n{_p.COMPACT_REMINDER_NOTE}"
    )
    compact = result["compact"]
    assert isinstance(compact, CompactState)
    assert compact.reminder_shown is True
    assert compact.version == 0


async def test_compact_reminder_silent_below_threshold(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
):
    state_cls, wrap_fn = meiva_compact_loaded
    setup = compact_setup(compact_reminder_tokens=400_000, auto_compact_tokens=800_000)
    result = await wrap_fn(
        reminder_state(state_cls),
        runtime_with_llm(make_fake_llm(), setup=setup),
        fake_config(),
    )
    assert result is None


async def test_compact_reminder_yields_to_force_above_ceiling(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
):
    state_cls, wrap_fn = meiva_compact_loaded
    setup = compact_setup(compact_reminder_tokens=0, auto_compact_tokens=1)
    result = await wrap_fn(
        reminder_state(state_cls),
        runtime_with_llm(make_fake_llm(LONG_SUMMARY), setup=setup),
        fake_config(),
    )

    assert result is None


async def test_compact_reminder_once_per_window(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
):
    state_cls, wrap_fn = meiva_compact_loaded
    setup = compact_setup(compact_reminder_tokens=1, auto_compact_tokens=1_000_000)
    state = reminder_state(state_cls, version=0, shown=True, seen=0)
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), setup=setup),
        fake_config(),
    )
    assert result is None


async def test_compact_reminder_rearms_after_compaction(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
):
    state_cls, wrap_fn = meiva_compact_loaded
    setup = compact_setup(compact_reminder_tokens=1, auto_compact_tokens=1_000_000)
    state = reminder_state(state_cls, version=1, shown=True, seen=0)
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), setup=setup),
        fake_config(),
    )

    assert result is not None
    compact = result["compact"]
    assert isinstance(compact, CompactState)
    assert compact.reminder_shown is True
    assert compact.reminder_seen_version == 1


async def test_compact_reminder_is_not_starved_by_agent_inbounds(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
):
    state_cls, wrap_fn = meiva_compact_loaded
    setup = compact_setup(compact_reminder_tokens=1, auto_compact_tokens=1_000_000)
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
        runtime_with_llm(make_fake_llm(), setup=setup),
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
):
    state_cls, wrap_fn = meiva_compact_loaded
    setup = compact_setup(compact_reminder_tokens=1, auto_compact_tokens=1_000_000)
    state = reminder_state(state_cls, messages=[SystemMessage(content="x" * 100_000)])
    result = await wrap_fn(
        state,
        runtime_with_llm(make_fake_llm(), setup=setup),
        fake_config(),
    )
    assert result is None
