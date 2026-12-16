"""The claim node refuses an unknown inbound kind and an external harness, and orders a stop's note."""

from dataclasses import replace
from typing import cast

import pytest
from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langgraph.runtime import Runtime

from agent.graph.claim.node import claim_node, settle_claimed_batch
from agent.graph.claim.tests.claim_support import make_runtime, scripted_inbox, thread_config
from agent.state import AgentState
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.lifecycle_text import interrupt_note
from base.agents.tests.langgraph_views import command_update
from base.api_contracts.agent_contract import Harness
from base.db.code_version_gate import ProcessDbGate
from base.host.boundary.json_values import is_object_list

_TID = 7


def _row(row_id: int, content: str, kind: str, source: str, **payload: object) -> ClaimedInbound:
    return ClaimedInbound(
        id=row_id,
        agent_id=_TID,
        content=content,
        kind=kind,
        source=source,
        payload=dict(payload) if payload else None,
    )


def _stop_note(row_id: int, source: str, *, with_message: bool) -> ClaimedInbound:
    extra: dict[str, object] = {} if with_message else {"passive": True}
    return _row(
        row_id,
        interrupt_note(source, with_message=with_message),
        "system_note",
        source,
        note_tag="lifecycle_interrupt",
        **extra,
    )


# meiva:note
# Unrecognized inbound kind = framework / DB schema desync: raise at once, never silently default
# to chat processing. The inbox keeps an unknown kind out of production batches, so the
# test hands the dispatch a claimed batch by value to reach its `case _:` fallback.
async def test_claim_unknown_kind_raises(*, database_gate: ProcessDbGate) -> None:
    runtime = make_runtime(agent_id=_TID, database_gate=database_gate)
    batch = [_row(99, "x", "bogus", "system")]

    with pytest.raises(ValueError, match="Unknown inbound kind"):
        await settle_claimed_batch(runtime.context, AgentState(), _TID, batch)


@pytest.mark.parametrize("harness_name", ["claude_code", "codex", "antigravity"])
async def test_claim_rejects_external_harness(
    harness_name: str, *, database_gate: ProcessDbGate
) -> None:
    runtime = make_runtime(agent_id=_TID, database_gate=database_gate)
    ext_ctx = replace(runtime.context, harness=Harness(harness_name))
    initial_state = AgentState(messages=[SystemMessage(content="sys")])

    with pytest.raises(RuntimeError, match="native meiva"):
        _ = await settle_claimed_batch(ext_ctx, initial_state, _TID, [])
    with pytest.raises(RuntimeError, match="native meiva"):
        _ = await claim_node(initial_state, Runtime(context=ext_ctx), thread_config(_TID))


# meiva:note
# The gateway writes the note and the message in one transaction, in that order. The claim that
# follows the cancelled turn reads them as its first input, so the agent knows who interrupted it
# and why before it reads anything that arrived later, a heartbeat included.
async def test_the_note_naming_the_interrupter_comes_before_its_message_and_a_heartbeat(
    *, database_gate: ProcessDbGate
) -> None:
    runtime = scripted_inbox(
        [
            _stop_note(1, "agent:7", with_message=True),
            _row(2, "do Y instead", "chat", "agent:7"),
            _row(3, "Heartbeat. Review.", "heartbeat", "system"),
        ],
        agent_id=_TID,
        database_gate=database_gate,
    )

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys"), HumanMessage(content="earlier")]),
        runtime,
        thread_config(_TID),
    )

    assert cmd.goto == "before_turn"
    assert cmd.update is not None
    texts = [str(m.content) for m in cast("list[AnyMessage]", cmd.update["messages"])]
    assert len(texts) == 3
    assert "Your running turn was interrupted by agent:7. Their message follows." in texts[0]
    assert "do Y instead" in texts[1]
    assert "Heartbeat" in texts[2]


# meiva:note
# A stop's note is passive but the gateway still wakes a native agent for it. The claim that wake starts
# puts the note into the message list and idles again: no model turn, and the row is consumed, so the
# agent's next input does not carry it a second time.
async def test_a_stops_passive_note_enters_the_history_and_the_agent_stays_idle(
    *, database_gate: ProcessDbGate
) -> None:
    runtime = scripted_inbox(
        [_stop_note(1, "user", with_message=False)], agent_id=_TID, database_gate=database_gate
    )
    earlier: list[AnyMessage] = [SystemMessage(content="sys"), HumanMessage(content="earlier")]

    first = await claim_node(
        AgentState(messages=earlier, halted=True), runtime, thread_config(_TID)
    )

    assert first.goto == "claim", "no model turn"
    first_update = command_update(first)
    assert first_update["halted"] is True
    raised = first_update["messages"]
    assert is_object_list(raised)
    noted: list[AnyMessage] = [m for m in raised if isinstance(m, HumanMessage)]
    assert len(noted) == len(raised)
    assert len(noted) == 1 and "interrupted by user." in str(noted[0].content)

    second = await claim_node(
        AgentState(messages=[*earlier, *noted], halted=True), runtime, thread_config(_TID)
    )

    assert second.goto == "__end__"
    assert not cast("dict[str, object]", second.update or {}).get("messages")


# meiva:note
# A stop's note is quiet only on its own: a heartbeat in the same batch has something to answer, so the
# batch goes on to the model by the existing rule, and the note is in the history once, ahead of it.
async def test_a_passive_note_beside_a_heartbeat_goes_on_to_the_model(
    *, database_gate: ProcessDbGate
) -> None:
    runtime = scripted_inbox(
        [
            _stop_note(1, "user", with_message=False),
            _row(2, "Heartbeat. Review.", "heartbeat", "system"),
        ],
        agent_id=_TID,
        database_gate=database_gate,
    )

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")], halted=True),
        runtime,
        thread_config(_TID),
    )

    assert cmd.goto == "before_turn"
    assert cmd.update is not None
    texts = [str(m.content) for m in cast("list[AnyMessage]", cmd.update["messages"])]
    assert len(texts) == 2
    assert "interrupted by user." in texts[0] and "Heartbeat" in texts[1]


# meiva:note
# The recovery path: the wake or the host was lost between the cancel and the claim, so the passive
# note is still pending when the next real input arrives. It rides in that claim, once, ahead of it.
async def test_an_unclaimed_passive_note_rides_in_the_next_real_inputs_claim(
    *, database_gate: ProcessDbGate
) -> None:
    runtime = scripted_inbox(
        [_stop_note(1, "user", with_message=False), _row(2, "carry on", "chat", "user")],
        agent_id=_TID,
        database_gate=database_gate,
    )

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")], halted=True),
        runtime,
        thread_config(_TID),
    )

    assert cmd.goto == "before_turn"
    assert cmd.update is not None
    texts = [str(m.content) for m in cast("list[AnyMessage]", cmd.update["messages"])]
    assert len(texts) == 2
    assert "interrupted by user." in texts[0] and "carry on" in texts[1]


async def test_claim_system_note_kind_appends_system_note_and_continues(
    *, database_gate: ProcessDbGate
) -> None:
    """A system-note inbound retains its content and tag when claimed."""
    runtime = scripted_inbox(
        [_row(1, "Context from a peer.", "system_note", "agent:405", note_tag="context")],
        agent_id=_TID,
        database_gate=database_gate,
    )

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")]), runtime, thread_config(_TID)
    )

    assert cmd.goto == "before_turn"
    msgs = command_update(cmd)["messages"]
    assert is_object_list(msgs)
    assert len(msgs) == 1
    note = msgs[0]
    assert isinstance(note, HumanMessage)
    assert "Context from a peer." in str(note.content)
    assert note.additional_kwargs.get("meiva_msg_type") == "system_note"
    assert note.additional_kwargs.get("meiva_note_tag") == "context"


# meiva:note
# A system_note inbound carrying a non-NoteTag payload fails loud: a writer bug must not silently
# render as the wrong timeline chip.
async def test_claim_system_note_unknown_tag_fails_loud(*, database_gate: ProcessDbGate) -> None:
    runtime = scripted_inbox(
        [_row(1, "boom", "system_note", "system", note_tag="not_a_tag")],
        agent_id=_TID,
        database_gate=database_gate,
    )

    with pytest.raises(ValueError, match="not a NoteTag value"):
        await claim_node(
            AgentState(messages=[SystemMessage(content="sys")]), runtime, thread_config(_TID)
        )
