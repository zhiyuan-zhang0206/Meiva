# meiva:note
# A restart that ends an unfinished turn continues it: the apply queues one pending note in
# the transaction that executes the restart, and the pending scan wakes the agent on whichever
# host runs next. On real Postgres, through the production graph, claim node and host; only
# the model is a test double. A restart interrupts the call or code run in flight only after
# it has waited its grace, which these tests grant by ageing the restart row.
# meiva:link agent/graph/docs/turn-interrupts.md

import asyncio
import pathlib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from textwrap import indent
from uuid import uuid4

import psutil
import pytest
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from psycopg import OperationalError
from psycopg.rows import tuple_row

from agent.db import claim_inbound_batch
from agent.ownership.hosted import admit_hosted_runtime
from base.agents.birth.spawn import latest_checkpoint_id
from base.agents.context import MeivaContext
from base.agents.incarnation.restart_transition import RestartTransition
from base.agents.incarnation.workspace_generation import lock_workspace_generation_marker
from base.agents.messages.inbound import InterruptReason
from base.agents.tests.units import spawn_agent
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db.tests.lost_ack import AsyncLostAckPool
from base.log.tests.log_records import LogRecords
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_METADATA,
    CheckpointSeal,
    RowDisposition,
    StopRequest,
)
from base.native_process.stop_timing import INTERRUPT_POLL_S
from services.agent_runner.agent_host.invocation import (
    InvocationHooks,
    PendingWorkResult,
    TurnCheckpoints,
    finish_completed_invocation,
)
from services.agent_runner.agent_host.runtime import StallTiming
from services.agent_runner.agent_host.scheduling.admission import AdmissionAttempts
from services.agent_runner.agent_host.stall_guard import TurnStallTimeoutError
from services.agent_runner.agent_host.tests.lifecycle.restart_cluster import Cluster, Host
from services.agent_runner.agent_host.tests.lifecycle.restart_cluster import cluster as cluster
from services.agent_runner.agent_host.tests.lifecycle.scripted_model import SCRIPTS, Script, Step

_ACCEPTED = "Restart was accepted from"


# meiva:note
# Code that says it is working, records its process id, and then waits for the test to let it
# go before it says `ending`. A test starts the restart while the code waits.
def _waiting_code(
    tmp_path: pathlib.Path, *, then: str = ""
) -> tuple[pathlib.Path, pathlib.Path, str]:
    started, go = tmp_path / "started", tmp_path / "go"
    code = (
        "import os, pathlib, time\n"
        f"pathlib.Path({str(started)!r}).write_text(str(os.getpid()))\n"
        "print('working', flush=True)\n"
        f"go = pathlib.Path({str(go)!r})\n"
        "end = time.monotonic() + 120\n"
        "while not go.exists() and time.monotonic() < end:\n"
        "    time.sleep(0.05)\n"
        "print('ending')\n"
        f"{then}"
    )
    return started, go, code


async def _until(condition: Callable[[], object], *, seconds: float = 60) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.05)


def _tool_results(messages: list[BaseMessage]) -> list[str]:
    return [str(m.content) for m in messages if isinstance(m, ToolMessage)]


def _notes(cluster: Cluster, agent_id: int) -> list[str]:
    return [n.content for n in cluster.inbound(agent_id, "system_note") if n.status == "pending"]


async def _seal(host: Host, agent_id: int) -> CheckpointSeal:
    saved = await host.checkpointer.aget_tuple({"configurable": {"thread_id": str(agent_id)}})
    assert saved is not None
    evidence: object = dict(saved.metadata).get(NATIVE_CHECKPOINT_METADATA)
    seal = CheckpointSeal.model_validate(evidence)
    assert seal.final
    return seal


# meiva:note
# A new host is woken by the pending note and runs the model again from the checkpoint.
async def _next_host_continues(
    cluster: Cluster, agent_id: int, script: Script
) -> list[BaseMessage]:
    assert await cluster.woken_by_a_new_host(agent_id)
    calls = script.calls
    second = await cluster.host()
    await asyncio.wait_for(second.host.run_turn(agent_id), 60)
    assert script.calls == calls + 1
    assert [n.status for n in cluster.inbound(agent_id, "system_note")] == ["done"]
    assert cluster.row(agent_id)[0] == "idling"
    messages = await second.messages(agent_id)
    assert str(messages[-1].content) == "MEIVA_DISPLAY_TO_USER\nresumed"
    await second.close()
    return script.histories[-1]


async def test_code_that_ends_inside_the_grace_is_not_interrupted_and_the_restart_lands_after_it(
    cluster: Cluster, tmp_path: pathlib.Path
) -> None:
    started, go, code = _waiting_code(tmp_path)
    agent_id, script = cluster.spawn(chat="go", steps=[Step(code=code), Step(text="resumed")])
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    await _until(started.exists)

    restart = cluster.send(agent_id, "", kind="restart")
    # meiva:note
    # A whole poll interval passes with the restart younger than its grace: the code runs on.
    await asyncio.sleep(INTERRUPT_POLL_S + 0.5)
    assert not turn.done()
    go.write_text("go")
    await asyncio.wait_for(turn, 60)

    # meiva:note
    # The restart took effect at the boundary after the code; the model was not asked again.
    [result] = _tool_results(await host.messages(agent_id))
    assert "working" in result and "ending" in result and "interrupted" not in result
    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert cluster.row(agent_id) == ("idling", None)
    assert script.calls == 1
    [note] = _notes(cluster, agent_id)
    assert note.startswith(f"{_ACCEPTED} user while your turn was unfinished.")
    assert restart == cluster.inbound(agent_id, "restart")[0].id
    await host.close()

    history = await _next_host_continues(cluster, agent_id, script)
    assert "ending" in _tool_results(history)[0]
    assert sum(note in str(m.content) for m in history) == 1


async def test_code_past_the_grace_is_killed_and_its_result_says_the_restart_ended_it(
    cluster: Cluster, tmp_path: pathlib.Path
) -> None:
    started, _go, code = _waiting_code(tmp_path)
    agent_id, script = cluster.spawn(chat="go", steps=[Step(code=code), Step(text="resumed")])
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    await _until(started.exists)
    code_pid = int(started.read_text())

    restart = cluster.send(agent_id, "", kind="restart")
    cluster.let_grace_pass(restart)
    await asyncio.wait_for(turn, 60)

    # meiva:note
    # The output so far stays, the marker names the restart, the child is gone, and the
    # remaining step of the turn is owed: the note that continues it was queued with the apply.
    [result] = _tool_results(await host.messages(agent_id))
    assert "working" in result and "ending" not in result
    assert "[interrupted by restart]" in result and "cancelled by" not in result
    await _until(lambda: not psutil.pid_exists(code_pid), seconds=10)
    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert cluster.row(agent_id) == ("idling", None)
    assert script.calls == 1
    assert len(_notes(cluster, agent_id)) == 1
    stop = (await _seal(host, agent_id)).first_stop
    assert stop is not None
    assert (stop.command_id, stop.reason, stop.source, stop.scope) == (
        restart,
        InterruptReason.RESTART,
        "user",
        "session",
    )
    await host.close()

    history = await _next_host_continues(cluster, agent_id, script)
    assert "[interrupted by restart]" in _tool_results(history)[0]


async def test_a_model_call_past_the_grace_is_dropped_and_the_turn_resumes(
    cluster: Cluster,
) -> None:
    agent_id, script = cluster.spawn(
        chat="go", steps=[Step(partial="half a sentence", holds=True), Step(text="resumed")]
    )
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    await asyncio.wait_for(script.entered.wait(), 60)

    restart = cluster.send(agent_id, "", kind="restart")
    # meiva:link agent/db/docs/db.md
    _ = cluster.conn.execute(
        "UPDATE inbound_messages SET status='claimed', claimed_at=now() WHERE id=%s", (restart,)
    )
    cluster.conn.commit()
    cluster.let_grace_pass(restart)
    await asyncio.wait_for(turn, 60)

    messages = await host.messages(agent_id)
    assert not any("half a sentence" in str(m.content) for m in messages)
    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert cluster.row(agent_id) == ("idling", None)
    assert script.calls == 1
    assert len(_notes(cluster, agent_id)) == 1
    stop = (await _seal(host, agent_id)).first_stop
    assert stop is not None
    assert (stop.command_id, stop.reason, stop.source, stop.scope) == (
        restart,
        InterruptReason.RESTART,
        "user",
        "session",
    )
    await host.close()

    history = await _next_host_continues(cluster, agent_id, script)
    assert not any("half a sentence" in str(m.content) for m in history)


async def test_an_idle_agent_is_restarted_without_a_note_and_stays_idle(
    cluster: Cluster, loguru_records: LogRecords
) -> None:
    agent_id, script = cluster.spawn(chat="hello", steps=[Step(text="hello back")])
    host = await cluster.host()
    await asyncio.wait_for(host.host.run_turn(agent_id), 60)
    assert script.calls == 1

    cluster.send(agent_id, "", kind="restart")
    await asyncio.wait_for(host.host.run_turn(agent_id), 60)

    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert cluster.inbound(agent_id, "system_note") == []
    assert cluster.row(agent_id) == ("idling", None)
    messages = await host.messages(agent_id)
    assert sum(f"{_ACCEPTED} user" in str(m.content) for m in messages) == 1
    assert not any("while your turn was unfinished" in str(m.content) for m in messages)
    assert script.calls == 1
    assert not await cluster.woken_by_a_new_host(agent_id)
    await host.close()


# meiva:note
# The host that ran the turn starts the resumed one itself. No dispatcher or scan loop runs in
# this cluster, so the only thing that can start the second turn is the wake the host makes
# once the apply has committed the note; the pending scan would find the same note up to its
# interval later.
async def test_the_host_wakes_the_resumed_turn_without_waiting_for_a_scan(
    cluster: Cluster,
) -> None:
    agent_id, script = cluster.spawn(
        chat="go", steps=[Step(partial="half a sentence", holds=True), Step(text="resumed")]
    )
    host = await cluster.host(wakes=True)
    host.scheduler.wake(agent_id)
    await asyncio.wait_for(script.entered.wait(), 60)

    restart = cluster.send(agent_id, "", kind="restart")
    cluster.let_grace_pass(restart)
    await _until(lambda: script.calls == 2, seconds=20)
    await _until(lambda: host.scheduler.task_for(agent_id) is None, seconds=20)

    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert [n.status for n in cluster.inbound(agent_id, "system_note")] == ["done"]
    messages = await host.messages(agent_id)
    assert str(messages[-1].content) == "MEIVA_DISPLAY_TO_USER\nresumed"
    assert not any("half a sentence" in str(m.content) for m in messages)
    assert sum("while your turn was unfinished" in str(m.content) for m in script.histories[1]) == 1
    await host.close()


async def test_host_admission_preserves_attempt_after_commit_and_readback_disconnect(
    cluster: Cluster,
) -> None:
    agent_id, _ = cluster.spawn(chat=None)
    host = await cluster.host()
    faults = AsyncLostAckPool(cluster.pool, fail_readback=True)
    host.host._admission_attempts = AdmissionAttempts(seeded_rng(), faults, home=host.host._home)
    try:
        with pytest.raises(OperationalError, match="receipt connection temporarily unavailable"):
            _ = await host.host._claim_runtime(agent_id, "same-wake")
        assert faults.lost and faults.readback_failed
        with cluster.conn.transaction():
            before = cluster.conn.execute(
                "SELECT write_lease_id FROM agents_meta WHERE id=%s", (agent_id,)
            ).fetchone()
        with lock_workspace_generation_marker(home=host.host._home, agent_id=agent_id):
            assert await host.host._claim_runtime(agent_id, "same-wake") is None
        retry = await host.host._claim_runtime(agent_id, "same-wake")
        assert retry is not None and retry.write_lease is not None
        assert before == (retry.write_lease.id,)
        with cluster.conn.transaction():
            assert cluster.conn.execute(
                "SELECT count(*) FROM audit_events WHERE agent_id=%s AND event_name='status_change' "
                "AND attributes ? 'admission_attempt_id'",
                (agent_id,),
            ).fetchone() == (1,)
    finally:
        await host.close()


@pytest.mark.parametrize("fail_readback", [False, True])
async def test_committed_restart_with_lost_ack_still_schedules_inline_resume(
    cluster: Cluster, tmp_path: pathlib.Path, fail_readback: bool
) -> None:
    agent_id, _ = cluster.spawn(chat=None, steps=[Step(text="resumed")])
    incarnation = await admit_hosted_runtime(
        cluster.pool, agent_id, cluster.machine.name(), uuid4(), db=cluster.database
    )
    assert incarnation is not None
    _ = cluster.send(agent_id, "", kind="restart")
    assert await claim_inbound_batch(cluster.pool, agent_id, incarnation=incarnation)
    host = await cluster.host()
    wake: list[int] = []
    faults = AsyncLostAckPool(cluster.pool, fail_readback=fail_readback)
    try:
        outcome = await finish_completed_invocation(
            faults,
            TurnCheckpoints(host.checkpointer, host.host._graph),
            agent_id,
            MeivaContext(original_incarnation=incarnation),
            PendingWorkResult(
                {"exit_requested": False, "restart_requested": True, "halted": False},
                checkpoint_flushed=True,
                trace_attached=True,
            ),
            InvocationHooks(
                drop_agent=host.host.drop_agent,
                wake_resumed=wake.append,
                home=tmp_path,
                bus=cluster.bus,
            ),
        )
    finally:
        await host.close()
    assert faults.lost and faults.readback_failed == fail_readback
    assert outcome is not None and not outcome.exited
    assert wake == [agent_id]
    assert len(_notes(cluster, agent_id)) == 1


# meiva:note
# Only a turn the restart resumed is woken: an idle agent's restart ends with its own turn,
# and no further turn starts for it.
async def test_the_host_starts_no_turn_after_an_idle_agents_restart(cluster: Cluster) -> None:
    agent_id, script = cluster.spawn(chat="hello", steps=[Step(text="hello back")])
    host = await cluster.host(wakes=True)
    host.scheduler.wake(agent_id)
    await _until(lambda: host.scheduler.task_for(agent_id) is None, seconds=20)

    cluster.send(agent_id, "", kind="restart")
    host.scheduler.wake(agent_id)
    await _until(lambda: host.scheduler.task_for(agent_id) is None, seconds=20)

    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert cluster.inbound(agent_id, "system_note") == []
    assert host.host.stats.turns_started == 2
    assert script.calls == 1
    await host.close()


# meiva:note
# A cancel halts a turn the user ended; the restart that follows must not resume it.
async def test_a_paused_agent_is_restarted_as_idle_not_as_an_interrupted_turn(
    cluster: Cluster,
) -> None:
    agent_id, script = cluster.spawn(chat="go", steps=[Step(holds=True)])
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    await asyncio.wait_for(script.entered.wait(), 60)
    cluster.send(agent_id, "", kind="interrupt")
    await asyncio.wait_for(turn, 60)
    assert cluster.inbound(agent_id, "interrupt")[0].status == "done"

    cluster.send(agent_id, "", kind="restart")
    await asyncio.wait_for(host.host.run_turn(agent_id), 60)

    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert cluster.inbound(agent_id, "system_note") == []
    messages = await host.messages(agent_id)
    assert sum(f"{_ACCEPTED} user" in str(m.content) for m in messages) == 1
    assert script.calls == 1
    await host.close()


async def test_a_restart_the_agent_asks_for_itself_resumes_the_turn_too(
    cluster: Cluster, tmp_path: pathlib.Path
) -> None:
    # meiva:note
    # `meiva.self.restart()` queues a `self` restart and raises `AgentRestart` in the exec
    # child; the child here raises it after the test has queued the row, as the SDK does.
    started, go, code = _waiting_code(
        tmp_path, then="from base.agents.lifecycle import AgentRestart\nraise AgentRestart()\n"
    )
    agent_id, script = cluster.spawn(chat="go", steps=[Step(code=code), Step(text="resumed")])
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    await _until(started.exists)

    own = cluster.send(agent_id, "", kind="restart", source="self")
    # meiva:note
    # Long past its grace, a self restart is still not an interrupt: the code ends itself.
    cluster.let_grace_pass(own)
    await asyncio.sleep(INTERRUPT_POLL_S + 0.5)
    assert not turn.done()
    go.write_text("go")
    await asyncio.wait_for(turn, 60)

    [result] = _tool_results(await host.messages(agent_id))
    assert "ending" in result and "interrupted" not in result
    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert cluster.row(agent_id) == ("idling", None)
    assert script.calls == 1
    [note] = _notes(cluster, agent_id)
    assert note.startswith(f"{_ACCEPTED} yourself while your turn was unfinished.")
    [queued] = cluster.inbound(agent_id, "system_note")
    assert queued.source == "self"
    stop = (await _seal(host, agent_id)).first_stop
    assert stop is not None
    assert (stop.command_id, stop.kind, stop.source) == (own, "self_restart", "self")
    await host.close()

    await _next_host_continues(cluster, agent_id, script)


def _stored_harness(cluster: Cluster, agent_id: int) -> object:
    cluster.conn.commit()
    row = cluster.conn.execute(
        "SELECT harness FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone()
    assert row is not None
    return row[0]


# meiva:note
# The next incarnation claims what waited behind the request in the order it arrived; the note
# that explains the switch comes with them.
async def _the_next_incarnation_claims_in_order(
    cluster: Cluster, agent_id: int, behind: list[int]
) -> None:
    owner = await admit_hosted_runtime(
        cluster.pool, agent_id, cluster.machine.name(), uuid4(), db=cluster.database
    )
    assert owner is not None
    batch = await claim_inbound_batch(cluster.pool, agent_id, incarnation=owner)
    assert [item.id for item in batch if item.kind == "chat"] == behind
    assert [item.kind for item in batch][-1] == "system_note"


# meiva:note
# The agent's own harness switch (the pending `self` restart the home runner records, carrying a
# `restart_transition`) is applied only when the turn ends: it is not an interrupt however long it
# has waited, the messages that arrived behind it stay pending in the order they arrived, and the
# switch is one commit that leaves the note the agent wakes to.
async def test_a_harness_switch_the_agent_asks_for_waits_for_its_turn_to_end(
    cluster: Cluster, tmp_path: pathlib.Path
) -> None:
    started, go, code = _waiting_code(tmp_path)
    agent_id, script = cluster.spawn(chat="go", steps=[Step(code=code), Step(text="not asked")])
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    await _until(started.exists)

    restart = cluster.send(
        agent_id,
        "I need a real shell",
        kind="restart",
        source="self",
        payload=RestartTransition(
            "codex", {"llm_model": "gpt-6.1-sol", "reasoning_effort": "medium"}
        ).payload(),
    )
    cluster.let_grace_pass(restart)
    behind = [
        cluster.send(agent_id, "first after the request"),
        cluster.send(agent_id, "second after the request"),
    ]
    await asyncio.sleep(INTERRUPT_POLL_S + 0.5)
    assert not turn.done()
    assert _stored_harness(cluster, agent_id) == "meiva"
    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["pending"]

    go.write_text("go")
    await asyncio.wait_for(turn, 60)
    await host.close()

    [result] = _tool_results(await host.messages(agent_id))
    assert "working" in result and "ending" in result and "interrupted" not in result
    assert script.calls == 1
    assert [r.status for r in cluster.inbound(agent_id, "restart")] == ["done"]
    assert cluster.row(agent_id) == ("idling", None)
    assert _stored_harness(cluster, agent_id) == "codex"
    [note] = [n for n in cluster.inbound(agent_id, "system_note") if n.status == "pending"]
    assert note.content == (
        "[Harness switched from 'meiva' to 'codex' by yourself]\n"
        "Nothing said before the switch is visible here; this message is the handoff."
        "\n\nI need a real shell"
    )
    assert note.source == "self"
    await _the_next_incarnation_claims_in_order(cluster, agent_id, behind)


def _assert_interrupted_fork_call(history: list[BaseMessage]) -> None:
    inherited = [m for m in history if isinstance(m, AIMessage) and m.tool_calls]
    assert len(inherited) == 1
    assert inherited[0].tool_calls[0]["id"] == "call_1"
    results = [m for m in history if isinstance(m, ToolMessage)]
    assert len(results) == 1 and results[0].tool_call_id == "call_1"
    assert str(results[0].content).startswith("[interrupted:")


async def test_fork_during_real_exec_inherits_call_without_its_effect(
    cluster: Cluster, tmp_path: pathlib.Path
) -> None:
    runs = tmp_path / "runs"
    started, go, code = _waiting_code(tmp_path)
    code = f"with open({str(runs)!r}, 'a') as stream:\n    stream.write('parent\\n')\n" + code
    parent, _ = cluster.spawn(chat="run once", steps=[Step(code=code), Step(text="parent resumed")])
    host = await cluster.host()
    turn = host.start_turn(parent)
    try:
        await _until(started.exists)
        with cluster.conn.cursor() as cursor:
            checkpoint = latest_checkpoint_id(cursor, parent)
        assert checkpoint is not None
        child = spawn_agent(
            machine=cluster.machine,
            catalog=cluster.catalog,
            authority=cluster.authority,
            database_gate=cluster.gate,
            fork_from=parent,
            fork_checkpoint=checkpoint,
            prompt="continue from the fork",
            prompt_source="user",
        )
        script = SCRIPTS[child] = Script(steps=[Step(text="child response")])
        await asyncio.wait_for(host.host.run_turn(child), 20)
        assert script.calls == 1
        _assert_interrupted_fork_call(script.histories[0])
        assert runs.read_text() == "parent\n"
        assert [row.status for row in cluster.inbound(parent, "chat")] == ["claimed"]
    finally:
        go.write_text("go")
        await asyncio.wait_for(turn, 20)
        await host.close()
    assert [row.status for row in cluster.inbound(parent, "chat")] == ["done"]


_COMPACT_LOCK = 937503


@contextmanager
def _hold_compact_checkpoint(cluster: Cluster) -> Generator[None]:
    _ = cluster.conn.execute(
        """
        CREATE FUNCTION hold_native_compact() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF jsonb_path_exists(NEW.metadata,
               '$.native_checkpoint.verdicts[*] ? (@.disposition == "defer")') THEN
                PERFORM pg_advisory_xact_lock(937503);
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER hold_native_compact BEFORE INSERT ON checkpoints
        FOR EACH ROW EXECUTE FUNCTION hold_native_compact()
        """
    )
    _ = cluster.conn.execute("SELECT pg_advisory_lock(%s)", (_COMPACT_LOCK,))
    cluster.conn.commit()
    try:
        yield
    finally:
        _ = cluster.conn.execute("SELECT pg_advisory_unlock(%s)", (_COMPACT_LOCK,))
        cluster.conn.commit()


def _compact_writer(cluster: Cluster) -> int | None:
    with cluster.conn.cursor(row_factory=tuple_row) as cursor:
        row = cursor.execute(
            "SELECT pid FROM pg_locks "
            "WHERE locktype='advisory' AND classid=0 AND objid=%s AND NOT granted",
            (_COMPACT_LOCK,),
        ).fetchone()
    match row:
        case None:
            return None
        case (int() as pid,):
            return pid
        case _:
            raise ValueError("PostgreSQL returned an invalid compact writer identity")


def _terminate_compact_writer(cluster: Cluster) -> None:
    writer = _compact_writer(cluster)
    assert writer is not None
    assert cluster.conn.execute("SELECT pg_terminate_backend(%s, 5000)", (writer,)).fetchone() == (
        True,
    )


def _chat_attempt(cluster: Cluster, row_id: int) -> tuple[object, object]:
    row = cluster.conn.execute(
        "SELECT status, claimed_at FROM inbound_messages WHERE id=%s", (row_id,)
    ).fetchone()
    assert row is not None
    return row[0], row[1]


async def _reserve_compact_contender(
    cluster: Cluster, host: Host, agent: int
) -> tuple[int, object]:
    fresh = cluster.send(agent, "reserved while the summary was running")
    owner = host.host._runtimes[agent].incarnation
    assert owner is not None
    [separate] = await claim_inbound_batch(cluster.pool, agent, incarnation=owner)
    assert separate.id == fresh and separate.claimed_at is not None
    return fresh, separate.claimed_at


def _compact_verdict_ids(cluster: Cluster, agent: int) -> list[int]:
    with cluster.conn.cursor(row_factory=tuple_row) as cursor:
        records = cursor.execute(
            "SELECT metadata->'native_checkpoint' FROM checkpoints WHERE thread_id=%s "
            "AND metadata ? 'native_checkpoint' ORDER BY checkpoint_id",
            (str(agent),),
        ).fetchall()
    return [
        verdict.attempt.row_id
        for row in records
        for verdict in CheckpointSeal.model_validate(row[0]).verdicts
        if verdict.disposition is RowDisposition.DEFER
    ]


async def _await_compact_save(host: Host, turn: asyncio.Task[None], *, killed: bool) -> None:
    if killed:
        with pytest.raises(OperationalError) as failure:
            await asyncio.wait_for(turn, 20)
        with pytest.raises(OperationalError) as retained:
            await host.close()
        assert retained.value is failure.value
    else:
        await asyncio.wait_for(turn, 20)
        await host.close()


@pytest.mark.parametrize("kill_writer", [False, True], ids=["commit", "rollback"])
async def test_manual_compact_defers_only_its_attempt_in_the_checkpoint_transaction(
    cluster: Cluster, tmp_path: pathlib.Path, kill_writer: bool
) -> None:
    started, go, code = _waiting_code(tmp_path)
    parent, script = cluster.spawn(
        chat="before compact",
        steps=[Step(code=code), Step(text="compacted", holds=True), Step(text="finished")],
    )
    host = await cluster.host()
    turn = host.start_turn(parent)
    killed = False
    try:
        with _hold_compact_checkpoint(cluster):
            await _until(started.exists)
            _ = cluster.send(parent, "", kind="compact_request")
            deferred = cluster.send(parent, "chat co-batched with compact")
            _ = go.write_text("go")
            await _until(lambda: script.calls == 2)
            old_attempt = _chat_attempt(cluster, deferred)
            assert old_attempt[0] == "claimed" and old_attempt[1] is not None
            fresh, fresh_attempt = await _reserve_compact_contender(cluster, host, parent)
            script.release.set()
            await _until(lambda: _compact_writer(cluster) is not None)
            assert _chat_attempt(cluster, deferred) == old_attempt
            assert _chat_attempt(cluster, fresh) == ("claimed", fresh_attempt)
            assert _compact_verdict_ids(cluster, parent) == []
            assert script.calls == 2
            if kill_writer:
                _terminate_compact_writer(cluster)
                killed = True
    finally:
        _ = go.write_text("go")
        script.release.set()
        try:
            await _await_compact_save(host, turn, killed=killed)
        finally:
            _ = cluster.conn.execute(
                "DROP TRIGGER hold_native_compact ON checkpoints; "
                "DROP FUNCTION hold_native_compact()"
            )
            cluster.conn.commit()
    assert _chat_attempt(cluster, fresh) == ("claimed", fresh_attempt)
    if kill_writer:
        assert _chat_attempt(cluster, deferred) == old_attempt
        assert _compact_verdict_ids(cluster, parent) == []
        assert script.calls == 2
    else:
        status, reclaimed_at = _chat_attempt(cluster, deferred)
        assert status == "done" and reclaimed_at != old_attempt[1]
        assert _compact_verdict_ids(cluster, parent) == [deferred]


@pytest.mark.parametrize("first", ["self", "user"])
async def test_interleaved_self_restart_and_user_stop_keep_first_attribution(
    cluster: Cluster, tmp_path: pathlib.Path, first: str
) -> None:
    started, go, code = _waiting_code(tmp_path)
    if first == "self":
        code = (
            "try:\n" + indent(code, "    ") + "except KeyboardInterrupt:\n"
            "    from base.agents.lifecycle import AgentRestart\n"
            "    raise AgentRestart()\n"
        )
    agent, _ = cluster.spawn(chat="go", steps=[Step(code=code)])
    host = await cluster.host()
    turn = host.start_turn(agent)
    try:
        await _until(started.exists)
        own = cluster.send(agent, "", kind="restart", source="self")
        user = cluster.send(agent, "", kind="interrupt", source="user")
        await asyncio.wait_for(turn, 20)
        stop = (await _seal(host, agent)).first_stop
        assert stop is not None
        assert stop.command_id == (own if first == "self" else user)
        assert stop.source == first
        assert stop.reason is (InterruptReason.RESTART if first == "self" else InterruptReason.USER)
    finally:
        go.write_text("go")
        await asyncio.wait_for(turn, 20)
        await host.close()


async def test_native_stall_records_system_stop_after_real_graph_unwind(cluster: Cluster) -> None:
    agent, script = cluster.spawn(chat="hold the model")
    host = await cluster.host(
        stall=StallTiming(scan_interval_s=0.05, no_progress_timeout_s=2, unwind_timeout_s=5)
    )
    try:
        turn = host.start_turn(agent)
        await asyncio.wait_for(script.entered.wait(), 10)
        with pytest.raises(TurnStallTimeoutError):
            await asyncio.wait_for(turn, 12)
        row = cluster.conn.execute(
            "SELECT payload->'native_stop_request', payload->>'native_stop_result', status "
            "FROM inbound_messages WHERE agent_id=%s AND source='system:stall_guard'",
            (agent,),
        ).fetchone()
        assert row is not None and row[1:] == ("stopped", "done")
        receipt = StopRequest.model_validate(row[0])
        assert receipt.kind == "stall" and receipt.reason is InterruptReason.SYSTEM
        saved = await host.checkpointer.aget_tuple({"configurable": {"thread_id": str(agent)}})
        assert saved is not None
        assert StopRequest.model_validate(dict(saved.metadata)["native_terminal_stop"]) == receipt
    finally:
        await host.close()
