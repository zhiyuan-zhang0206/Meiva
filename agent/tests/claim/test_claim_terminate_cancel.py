# meiva:note
# Claim handling for interrupt, restart, and the hosted turn boundary.

from collections.abc import Callable
from dataclasses import replace

import psycopg
import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END
from langgraph.runtime import Runtime
from psycopg_pool import AsyncConnectionPool

from agent.graph import claim_node
from agent.graph.claim.tests.claim_support import (
    await_inbound_visible,
    insert_inbound_kind,
    make_runtime,
    thread_config,
)
from agent.state import AgentState
from agent.tests.claim.claim_status_support import await_status, set_agent_status
from agent.tests.claim.claim_status_support import running_agent as running_agent
from base.agents.inbox.insert import insert_inbound_message
from base.agents.tests.langgraph_views import command_update, update_messages
from base.agents.tests.units import spawn_agent
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.config.tests.configuration import defaults
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.tests.live_capture import LiveEvents
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog


async def test_claim_turn_boundary_ends_invocation_instead_of_waiting(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    """One graph invocation = one TURN: a claim pass that finds nothing to do
    AFTER this invocation already routed work (turn_active=True) ends the
    invocation (goto END, exit_requested stays False → the runloop re-invokes)
    instead of blocking in _wait_for_batch — that is what closes the per-turn
    root span at the turn boundary. Would hang here if it blocked, so a plain
    return IS the lock."""
    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")], halted=True, turn_active=True),
        make_runtime(ops_pool=aops_pool, database_gate=database_gate),
        thread_config(tid),
    )
    assert cmd.goto == END
    # meiva:note
    # Turn boundary only: no process exit. The wake polarity belongs to the boundary —
    # it resets so the next invocation resolves its own.
    assert cmd.update == {"turn_active": False, "non_human_wake": False}


async def test_claim_hosted_ends_turn_instead_of_parking(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    """Hosted mode has no process to park: a fresh invocation (turn_active=False)
    that finds nothing must goto END with `turn_idle`, not enter the IDLING wait.

    No inbound is inserted; the empty queue must end the invocation immediately.

    The host drops the idle task and creates a fresh one on the next wake.
    """
    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")], halted=True, turn_active=False),
        make_runtime(ops_pool=aops_pool, database_gate=database_gate),
        thread_config(tid),
    )

    assert cmd.goto == END
    assert cmd.update == {"turn_active": False, "turn_idle": True, "non_human_wake": False}


async def test_claim_hosted_never_enters_idling_status(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    """The hosted claim branch never writes status: `_wait_for_batch` would flip
    to IDLING before it blocks, while the host owns running/idling around the
    task itself. A direct hosted claim therefore leaves its running row alone."""
    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    with db_conn.cursor() as cur:
        cur.execute("UPDATE agents_meta SET status = 'running' WHERE id = %s", (tid,))
    db_conn.commit()

    await claim_node(
        AgentState(messages=[SystemMessage(content="sys")], halted=True, turn_active=False),
        make_runtime(ops_pool=aops_pool, database_gate=database_gate),
        thread_config(tid),
    )

    with db_conn.cursor() as cur:
        cur.execute("SELECT status FROM agents_meta WHERE id = %s", (tid,))
        row = cur.fetchone()
    assert row is not None
    # The row was already running; the hosted claim branch must return without
    # touching it.
    assert row[0] == "running", f"hosted claim left status {row[0]!r}"


async def test_claim_hosted_still_dispatches_an_available_batch(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    """Hosted mode changes only the empty-batch branch. When the first SELECT
    finds work, dispatch is byte-for-byte the process path — the turn runs, and
    `turn_idle` is NOT set (the host must re-invoke, not end the task)."""
    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    insert_inbound_message(
        db_conn, tid, "hello", kind="chat", source="user", bus=event_bus, database=database
    )

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")], halted=True, turn_active=False),
        make_runtime(ops_pool=aops_pool, database_gate=database_gate),
        thread_config(
            tid,
        ),
    )

    assert cmd.goto == "before_turn"
    update = command_update(cmd)
    assert update["turn_active"] is True
    assert update.get("turn_idle") in (None, False)


# meiva:note
# interrupt inbound → pause: halted=True + re-enter CLAIM (-> idle), NOT END
#     (process stays alive). No lifecycle marker (a pause leaves no trace). The row is an
#     external harness's; the claim handler emits no event for it.
# re-enter claim to idle (alive), not END (dead)
# no marker appended — pause is silent (state.messages already had the sys msg)
async def test_claim_interrupt_kind_halts_to_idle_without_marker(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    live_events: LiveEvents,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    insert_inbound_kind(db_conn, tid, "", "interrupt", source="user")

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")]),
        make_runtime(
            ops_pool=aops_pool, event_publisher=live_events.publisher, database_gate=database_gate
        ),
        thread_config(tid),
    )
    assert cmd.goto == "claim"
    assert cmd.goto != END
    update = command_update(cmd)
    assert update["halted"] is True
    assert update["messages"] == []


# meiva:note
# User sends a chat, then clicks Stop while the agent's code is executing;
#     both land pending and are claimed in one batch (the interrupt aborts the
#     in-flight node, which returns to claim). The cancel stopped the OLD work, but
#     the fresh chat is new intent — claim must wake straight to before_llm with
#     halted=False and the chat committed, NOT idle. Regression: the cancel arm
#     used to unconditionally set halted=True + re-enter claim, stranding the
#     co-batched chat in state.messages (surfaced to the UI via InboundCommitted)
#     until some later inbound happened to arrive — "message picked up but the
#     agent never continued".
# chat first (older id), then cancel — the real sequence: message queued,
# then Stop pressed mid-execution.
# non-empty state = an in-flight turn (not cold start); the exec/llm
# node already aborted and returned here with halted=True.
# wake to run the LLM on the new chat, not idle
# the co-batched chat is committed and drives the turn
async def test_claim_interrupt_with_chat_cobatch_wakes_to_process_chat(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    live_events: LiveEvents,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    insert_inbound_message(
        db_conn, tid, "please also do X", source="user", bus=event_bus, database=database
    )
    cancel_id = insert_inbound_kind(db_conn, tid, "", "interrupt", source="user")
    await await_inbound_visible(aops_pool, cancel_id)

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys"), HumanMessage(content="earlier")]),
        make_runtime(
            ops_pool=aops_pool, event_publisher=live_events.publisher, database_gate=database_gate
        ),
        thread_config(
            tid,
        ),
    )

    assert cmd.goto == "before_turn"
    update = command_update(cmd)
    assert update["halted"] is False
    msgs = update_messages(update)
    assert len(msgs) == 1
    assert isinstance(msgs[0], HumanMessage)
    assert "please also do X" in msgs[0].content


# meiva:note
# Same as above but the cancel is the OLDER row (user clicks Stop, then
#     sends a new message while both are still pending). The wake decision is
#     order-independent — a chat anywhere in the cancel batch means new intent to
#     process, so goto=before_llm + halted=False regardless of insertion order.
# cancel first (older id), then chat
async def test_claim_interrupt_before_chat_cobatch_wakes_to_process_chat(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    insert_inbound_kind(db_conn, tid, "", "interrupt", source="user")
    chat_id = insert_inbound_message(
        db_conn, tid, "new instruction", source="user", bus=event_bus, database=database
    )
    await await_inbound_visible(aops_pool, chat_id)

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys"), HumanMessage(content="earlier")]),
        make_runtime(ops_pool=aops_pool, database_gate=database_gate),
        thread_config(
            tid,
        ),
    )

    assert cmd.goto == "before_turn"
    update = command_update(cmd)
    assert update["halted"] is False
    msgs = update_messages(update)
    assert len(msgs) == 1
    assert isinstance(msgs[0], HumanMessage)
    assert "new instruction" in msgs[0].content


async def test_claim_lifecycle_marker_drops_timestamp_when_disabled(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    # meiva:note
    # message_timestamps=False → no timestamp: the open tag leads, then the text, no stray space.
    # meiva:link agent/messages/docs/message-format.md
    from agent.ownership.tests.ownership_support import admit_owner, agent_row

    tid = agent_row(db_conn)
    insert_inbound_kind(db_conn, tid, "", "restart", source="user")
    owner = await admit_owner(aops_pool, tid, database_gate=database_gate)
    runtime = make_runtime(ops_pool=aops_pool, database_gate=database_gate)
    runtime = Runtime(
        context=replace(
            runtime.context,
            original_incarnation=owner,
            agent=AgentSlices.resolve({"message_timestamps": False}, default_reader=defaults()),
        )
    )

    cmd = await claim_node(
        AgentState(),
        runtime,
        thread_config(
            tid,
        ),
    )
    update = command_update(cmd)
    content = update_messages(update)[-1].content
    assert isinstance(content, str)
    assert content.startswith("<system_note>\nRestart was accepted from user")


async def test_claim_restart_kind_hosted_ends_turn_and_stays_runnable(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, *, database_gate: ProcessDbGate
):
    """Hosted restart: goto END with `restart_requested` (not `exit_requested`),
    leaves lifecycle application to the host after the acceptance checkpoint
    has been flushed."""
    from agent.tests.claim.test_inbound_ownership import admit_owner, agent_row

    tid = agent_row(db_conn)
    owner = await admit_owner(aops_pool, tid, database_gate=database_gate)
    restart_id = insert_inbound_kind(db_conn, tid, "", "restart", source="user")
    await await_inbound_visible(aops_pool, restart_id)

    runtime = make_runtime(ops_pool=aops_pool, database_gate=database_gate)
    runtime = Runtime(context=replace(runtime.context, original_incarnation=owner))
    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")]),
        runtime,
        thread_config(tid),
    )

    assert cmd.goto == END
    update = command_update(cmd)
    assert update["restart_requested"] is True
    assert update["exit_requested"] is False
    assert update["messages"] == []
    assert update["halted"] is False
    await await_status(aops_pool, tid, "running")
    assert db_conn.execute(
        "SELECT status FROM inbound_messages WHERE id=%s", (restart_id,)
    ).fetchone() == ("claimed",)


# meiva:note
# cancel + restart in the same batch (user clicks Stop then Restart) → restart wins over cancel:
#     exits normally via restart; the pause intent is absorbed into 'silent idle after restart'
#     (halted=True preserved).
# restart exit, not the cancel pause branch
# idle before restart (halted=True) + external → silent after restart
# No phantom cancellation: the successor will consume the still-pending command.
@pytest.mark.flaky
async def test_claim_interrupt_batched_with_restart_idle_restart_silent(
    running_agent: Callable[[], int],
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    live_events: LiveEvents,
    *,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    tid = running_agent()
    set_agent_status(db_conn, tid, "running")
    insert_inbound_kind(db_conn, tid, "", "interrupt", source="user")
    restart_id = insert_inbound_kind(db_conn, tid, "", "restart", source="user")
    await await_inbound_visible(aops_pool, restart_id)

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")], halted=True),
        make_runtime(
            ops_pool=aops_pool, event_publisher=live_events.publisher, database_gate=database_gate
        ),
        thread_config(
            tid,
        ),
    )

    assert cmd.goto == END
    update = command_update(cmd)
    assert update["halted"] is True
    assert db_conn.execute(
        "SELECT status FROM inbound_messages WHERE agent_id=%s AND kind='interrupt'", (tid,)
    ).fetchone() == ("pending",)
    await await_status(aops_pool, tid, "running")
