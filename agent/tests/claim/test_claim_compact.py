"""The claim node's compact inbounds: summary, request, retries, supersession and the batches they share with chat and restart."""

import httpx
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langchain_core.messages.modifier import RemoveMessage

from agent.graph import claim_node
from agent.graph.claim.tests.claim_support import (
    make_runtime,
    queue_inbound,
    thread_config,
)
from agent.graph.hooks.compact import compose_summary_message
from agent.state import AgentState, CompactState
from agent.tests.claim.claim_status_support import (
    compact_tail,
    pair_compact_cycles,
)
from agent.tests.scripted_model import ScriptedChatModel
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.tests.langgraph_views import command_update
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db.code_version_gate import ProcessDbGate
from base.events.live.tests.live_capture import LiveEvents

_TID = 7


def scripted_llm(summary: str = "synthetic compaction summary") -> ScriptedChatModel:
    return ScriptedChatModel(replies=[AIMessage(content=summary)])


async def test_claim_compact_summary_replaces_messages_with_remove_sentinel(
    *,
    database_gate: ProcessDbGate,
):
    """compact_summary inbound (written by agent meiva.compact) → claim returns
    Command containing RemoveMessage(REMOVE_ALL_MESSAGES) sentinel + summary.
    The entire history is replaced, leaving no raw tail. Does **not** call LLM."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    summary_text = "agent-written summary text"
    queue_inbound(rows, tid, summary_text, "compact_summary")

    # state already has some messages (simulate last turn's history) — messages[0] must be
    # SystemMessage (invariant after first claim round injects it)
    sys_msg = SystemMessage(content="<test sys prompt>")
    initial_msgs: list[AnyMessage] = [
        sys_msg,
        *(HumanMessage(content=f"old-{i}") for i in range(8)),
    ]
    state = AgentState(messages=initial_msgs)

    fake_llm = scripted_llm("LLM should not be called")
    cmd = await claim_node(
        state,
        make_runtime(
            inbox=rows, llm=fake_llm, database_gate=database_gate, timestamps_enabled=False
        ),
        thread_config(
            tid,
        ),
    )

    assert fake_llm.requests == []
    tail = compact_tail(cmd)
    assert isinstance(tail[0], HumanMessage)
    assert tail[0].content == compose_summary_message(summary_text, inputs=TimestampPolicy.off())  # pyright: ignore[reportUnknownMemberType]


async def test_claim_compact_summary_bumps_compact_version(
    *,
    database_gate: ProcessDbGate,
):
    """Agent-authored compact (claim path) advances compact.version, matching the
    forced path's before_llm hook — this REMOVE_ALL stripped the messages just the
    same, so Layer 3 subscribers (meiva_code's context-file re-injection, the
    reminder re-arm) must see it. Without the bump a self-compact is invisible to
    them."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "agent summary", "compact_summary")
    state = AgentState(
        messages=[SystemMessage(content="<sys>"), HumanMessage(content="old")],
        compact=CompactState(version=5),
    )

    cmd = await claim_node(
        state,
        make_runtime(
            inbox=rows,
            llm=scripted_llm("LLM should not be called"),
            database_gate=database_gate,
        ),
        thread_config(
            tid,
        ),
    )

    assert cmd.update["compact"].version == 6  # type: ignore[index]


async def test_claim_compact_request_calls_backend_llm(
    *,
    database_gate: ProcessDbGate,
):
    """compact_request inbound (user "/compact") → claim calls generate_summary,
    running backend LLM to generate a summary, then replaces messages."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "compact_request")

    sys_msg = SystemMessage(content="<test sys prompt>")
    initial_msgs: list[AnyMessage] = [
        sys_msg,
        *(HumanMessage(content=f"history-{i}") for i in range(10)),
    ]
    state = AgentState(messages=initial_msgs)

    fake_llm = scripted_llm("LLM-generated summary")
    cmd = await claim_node(
        state,
        make_runtime(
            inbox=rows, llm=fake_llm, database_gate=database_gate, timestamps_enabled=False
        ),
        thread_config(
            tid,
        ),
    )

    tail = compact_tail(cmd)
    assert tail[0].content == compose_summary_message(
        "LLM-generated summary", inputs=TimestampPolicy.off()
    )  # pyright: ignore[reportUnknownMemberType]


async def test_claim_compact_request_emits_live_run_pair_with_durable_anchor(
    live_events: LiveEvents,
    *,
    database_gate: ProcessDbGate,
):
    """Task #3323: the claim-path compact run (UI Compact / auto-resurrect)
    emits compact_started before the Compaction LLM call and
    compact_finished(success) when the summary is applied — same compact_id —
    and the summary message carries the durable anchor meiva_compact_id."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "compact_request")
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            *(HumanMessage(content=f"history-{i}") for i in range(8)),
        ]
    )

    cmd = await claim_node(
        state,
        make_runtime(
            inbox=rows,
            llm=scripted_llm("LLM-generated summary"),
            event_publisher=live_events.publisher,
            database_gate=database_gate,
        ),
        thread_config(tid),
    )

    [(started, finished)] = await pair_compact_cycles(live_events)
    assert started["mode"] == "request"
    assert finished["status"] == "success"
    assert cmd.goto == "init_context"
    tail = compact_tail(cmd)
    assert tail[0].additional_kwargs["meiva_compact_id"] == started["compact_id"]  # pyright: ignore[reportUnknownMemberType]


async def test_claim_two_compact_requests_second_replaces_first(
    live_events: LiveEvents,
    *,
    database_gate: ProcessDbGate,
):
    """Two compact_requests claimed in one batch (double-triggered Compact):
    the later summary wins the payload slot; the earlier run's generated
    summary can never be applied, so its live block closes as `replaced`
    (task #3323) and the applied summary is the second one."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "compact_request")
    queue_inbound(rows, tid, "", "compact_request")
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            *(HumanMessage(content=f"history-{i}") for i in range(8)),
        ]
    )
    llm = ScriptedChatModel(
        replies=[AIMessage(content="first summary"), AIMessage(content="second summary")]
    )

    cmd = await claim_node(
        state,
        make_runtime(
            inbox=rows,
            llm=llm,
            event_publisher=live_events.publisher,
            database_gate=database_gate,
            timestamps_enabled=False,
        ),
        thread_config(tid),
    )

    pairs = await pair_compact_cycles(live_events)
    assert [p[1]["status"] for p in pairs] == ["replaced", "success"]
    assert len(llm.requests) == 2
    tail = compact_tail(cmd)
    assert tail[0].content == compose_summary_message(
        "second summary", inputs=TimestampPolicy.off()
    )  # pyright: ignore[reportUnknownMemberType]
    assert tail[0].additional_kwargs["meiva_compact_id"] == pairs[1][0]["compact_id"]  # pyright: ignore[reportUnknownMemberType]


async def test_claim_compact_summary_supersedes_pending_request_and_closes_it_replaced(
    live_events: LiveEvents,
    *,
    database_gate: ProcessDbGate,
):
    """A batch whose compact_request is followed by an agent compact_summary:
    the request's LLM run produced a summary, but the summary overwrites the
    payload slot, so the run's live block closes as `replaced` (task #3323)
    and the applied summary is the agent-authored one (no live-run anchor).
    """
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "compact_request")
    queue_inbound(rows, tid, "agent-authored summary", "compact_summary")
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            *(HumanMessage(content=f"history-{i}") for i in range(8)),
        ]
    )
    llm = scripted_llm("llm-generated summary")

    cmd = await claim_node(
        state,
        make_runtime(
            inbox=rows,
            llm=llm,
            event_publisher=live_events.publisher,
            database_gate=database_gate,
            timestamps_enabled=False,
        ),
        thread_config(tid),
    )

    [(started, finished)] = await pair_compact_cycles(live_events)
    assert started["mode"] == "request"
    assert finished["status"] == "replaced"
    assert len(llm.requests) == 1
    tail = compact_tail(cmd)
    assert tail[0].content == compose_summary_message(
        "agent-authored summary", inputs=TimestampPolicy.off()
    )  # pyright: ignore[reportUnknownMemberType]
    assert "meiva_compact_id" not in tail[0].additional_kwargs  # pyright: ignore[reportUnknownMemberType]


async def test_claim_cancel_beats_pending_compact_and_closes_it_replaced(
    live_events: LiveEvents,
    *,
    database_gate: ProcessDbGate,
):
    """cancel co-batched with an already-run compact_request: the cancel path
    drops the compact payload instead of applying it — the run's live block
    must still close (replaced), and no summary enters the new context."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "compact_request")
    queue_inbound(rows, tid, "", "interrupt", source="user")
    state = AgentState(
        messages=[
            SystemMessage(content="<sys>"),
            *(HumanMessage(content=f"history-{i}") for i in range(8)),
        ]
    )

    cmd = await claim_node(
        state,
        make_runtime(
            inbox=rows,
            llm=scripted_llm("never applied"),
            event_publisher=live_events.publisher,
            database_gate=database_gate,
        ),
        thread_config(tid),
    )

    [(started, finished)] = await pair_compact_cycles(live_events)
    assert started["mode"] == "request"
    assert finished["status"] == "replaced"
    assert cmd.goto == "claim"
    update = command_update(cmd)
    assert update["halted"] is True
    assert "context_reset" not in update


async def test_claim_compact_request_empty_conversation_consumed_as_noop(
    *,
    database_gate: ProcessDbGate,
):
    """compact_request on no conversation messages (only SystemMessage) is a normal user operation,
    not a fault — consumed as a no-op: does not issue LLM request, does not replace messages,
    does not raise an error (raising would crash the process after the batch is already claimed,
    losing the consumed inbound row)."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "compact_request")

    sys_msg = SystemMessage(content="<test sys prompt>")
    state = AgentState(messages=[sys_msg])  # only the system prompt, no conversation

    fake_llm = scripted_llm("should not be generated")
    cmd = await claim_node(
        state,
        make_runtime(inbox=rows, llm=fake_llm, database_gate=database_gate),
        thread_config(
            tid,
        ),
    )

    assert fake_llm.requests == []
    assert not any(isinstance(m, RemoveMessage) for m in cmd.update["messages"])  # type: ignore[index]


# meiva:note
# A compact_request whose first compaction call fails with a transient provider error is retried; a later attempt's summary is applied (the auto-compact hook's retry semantics).
async def test_claim_compact_request_retries_then_succeeds(
    *,
    database_gate: ProcessDbGate,
):
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "compact_request")

    sys_msg = SystemMessage(content="<test sys prompt>")
    initial_msgs: list[AnyMessage] = [
        sys_msg,
        *(HumanMessage(content=f"history-{i}") for i in range(10)),
    ]
    state = AgentState(messages=initial_msgs)

    llm = ScriptedChatModel(
        replies=[httpx.ConnectError("wire lost"), AIMessage(content="retried summary")]
    )

    cmd = await claim_node(
        state,
        make_runtime(inbox=rows, llm=llm, database_gate=database_gate, timestamps_enabled=False),
        thread_config(
            tid,
        ),
    )

    assert len(llm.requests) == 2
    tail = compact_tail(cmd)
    assert tail[0].content == compose_summary_message(
        "retried summary", inputs=TimestampPolicy.off()
    )  # pyright: ignore[reportUnknownMemberType]


async def test_claim_compact_summary_with_chat_in_same_batch_defers_chat(
    *,
    database_gate: ProcessDbGate,
):
    """A chat sent between the agent's meiva.self.compact and claim's wake lands in
    the same batch as the compact_summary — it must not be lost, and it must NOT
    survive the compact as a raw message. The compact wipes cleanly (tail = the
    summary alone); the host's settlement hands the chat to the next claim in the
    freshly established context. Regression: the chat used to
    be parked after the summary (the extra_msgs tail), which the user observed
    as original messages surviving a compact."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    summary_text = "agent summary"
    queue_inbound(rows, tid, summary_text, "compact_summary")
    queue_inbound(rows, tid, "user during compact", "chat", source="user")

    sys_msg = SystemMessage(content="<test sys prompt>")
    initial_msgs: list[AnyMessage] = [
        sys_msg,
        *(HumanMessage(content=f"old-{i}") for i in range(7)),
    ]
    state = AgentState(messages=initial_msgs)

    cmd = await claim_node(
        state,
        make_runtime(inbox=rows, database_gate=database_gate, timestamps_enabled=False),
        thread_config(
            tid,
        ),
    )

    # The compact is a clean wipe: the parked tail is the summary alone.
    tail = compact_tail(cmd)
    assert len(tail) == 1  # pyright: ignore[reportUnknownArgumentType]
    assert tail[0].content == compose_summary_message(summary_text, inputs=TimestampPolicy.off())  # pyright: ignore[reportUnknownMemberType]
    assert cmd.goto == "init_context"
