from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.graph import build_graph
from agent.graph.exec.tests.process_inputs import live_parent_facts
from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from base.agents.inbox.insert import insert_inbound_message
from base.agents.observation.snapshot import select_one
from base.agents.recovery.breaker import HALT_REASON_QUOTA_EXHAUSTED
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import clock_over, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.harness import (
    BridgeEvent,
    HarnessBridge,
    HarnessInput,
    InputInContext,
    Reconciliation,
    SessionFailed,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.lm.harness.cancel import CancelReport
from base.lm.harness.registration import SecureRandom
from base.lm.harness.session import (
    BackgroundItem,
    BackgroundKind,
    BackgroundWork,
    InputsNotWrittenError,
)
from base.packages.plugins.extensions import ExtensionRegistry
from base.paths import workspace_dir
from base.sessions.tests.poll_until import poll_until_async
from ops.agents.wake import transition_terminated_to_unclaimed_idling
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.dispatcher import InboundWakeDispatcher, TurnScheduler
from services.agent_runner.agent_host.host import AgentHost
from services.agent_runner.agent_host.runtime import AgentRuntime
from services.agent_runner.agent_host.scheduling.wake_screening import read_stored_config
from services.agent_runner.agent_host.tests.host_policy import configured_policy
from services.agent_runner.agent_host.tests.lifecycle import scripted_model
from services.agent_runner.agent_host.tests.runtime.host_support import (
    BuildWith,
    EventTap,
    GatedGraph,
    Rig,
    Row,
)


class _ScriptedHarnessSession:
    def __init__(
        self,
        *,
        start_error: BaseException | None = None,
        exit_code: int | None = None,
        on_deliver: Any = None,
    ) -> None:
        self.session_id: str | None = "sess-1"
        self.generation = 1
        self.exit_code = exit_code
        self._start_error = start_error
        self._on_deliver = on_deliver
        self._queue: asyncio.Queue[BridgeEvent | None] = asyncio.Queue()
        self.closed = False
        self.background = BackgroundWork()
        self.interrupt_terminal: TurnCompleted | None = None
        self.interrupt_calls = 0

    def background_work(self) -> BackgroundWork:
        return self.background

    async def start(self, *, resume: str | None = None) -> None:
        del resume
        if self._start_error is not None:
            raise self._start_error

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        if self._on_deliver is not None:
            self._on_deliver(inputs, self._queue)

    async def reconcile(self, keys: Sequence[str]) -> Mapping[str, Reconciliation]:
        return dict.fromkeys(keys, Reconciliation.UNKNOWN)

    def adopt(self, keys: Sequence[str]) -> None:
        del keys

    async def events(self) -> AsyncIterator[BridgeEvent]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport | None:
        self.interrupt_calls += 1
        terminal = self.interrupt_terminal
        if terminal is None:
            return None
        self._queue.put_nowait(terminal)
        await asyncio.sleep(0)
        return CancelReport(
            turn_id=turn_id or terminal.turn_id,
            interrupt_ms=1.0,
            settled=True,
            observed=(),
            remaining=(),
            waited_ms=0.0,
            cli_pid=None,
            cli_alive=True,
        )

    async def close(self, *, reason: str = "closed") -> None:
        del reason
        self.closed = True
        await self._queue.put(None)


def _bridge_for(
    session: _ScriptedHarnessSession, agent_id: int, harness: Harness = Harness.CLAUDE_CODE
) -> HarnessBridge:
    return HarnessBridge(
        harness,
        agent_id,
        lambda _handle: session,
        timestamp_prefix=lambda: "",
        machine="this-box",
        registration_ttl_seconds=60.0,
        clock=system_clock(),
        handle_rng=SecureRandom(seeded_rng(1)),
        controller_pid=100,
    )


async def _pin_cached_bridge(
    host: AgentHost, pool: AsyncConnectionPool[Any], agent_id: int, bridge: HarnessBridge
) -> None:
    stored = await read_stored_config(pool, agent_id)
    assert stored is not None
    incarnation = await admit_hosted_runtime(
        pool, agent_id, host._machine, host._owner, db=host._db
    )
    assert incarnation is not None
    assert await settle_hosted_runtime(pool, incarnation, bus=host._bus)
    host._runtimes[agent_id] = AgentRuntime(
        fingerprint=stored.fingerprint,
        llm=None,
        harness=bridge.harness,
        harness_bridge=bridge,
        incarnation=incarnation,
    )


async def test_startup_failure_persists_sanitized_reason_and_clears_stale_exit(
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    database: Database,
    event_bus: EventBus,
    rig: Rig,
) -> None:
    agent_id = 701
    checkpointer = await build_checkpointer(aops_pool, checkpoint_interval=1)
    graph = build_graph(
        checkpointer, ExtensionRegistry(), parent=live_parent_facts(), rng=seeded_rng(0)
    )
    host = rig.host(
        {agent_id: Row(status="idling", harness="claude_code")},
        graph,
        catalog=None,
        policy=configured_policy(),
        checkpointer=checkpointer,
        workload_pool=aops_pool,
        control_pool=aops_pool,
        bus=event_bus,
    )
    proxy_val = "fixture-proxypass"
    bearer_val = "fixture-bearer-999"
    session = _ScriptedHarnessSession(
        start_error=OSError(
            "proxy connect failed "
            + "https://"
            + f"u:{proxy_val}@127.0.0.1:7890 "
            + "Authorization: Bearer "
            + bearer_val
        ),
        exit_code=None,
    )
    await _pin_cached_bridge(host, aops_pool, agent_id, _bridge_for(session, agent_id))
    # meiva:note
    # Seed a stale exit_code=0 from an earlier session to verify startup crash does not leave it.
    db_conn.execute(
        "UPDATE agents_meta SET harness_exit_code = 0, harness_exit_at = now() WHERE id = %s",
        (agent_id,),
    )
    db_conn.commit()
    insert_inbound_message(
        db_conn, agent_id, "start worker", "agent:1", bus=event_bus, database=database
    )

    try:
        await asyncio.wait_for(host.run_turn(agent_id), 15)
        await host._sessions.join(agent_id)
        db_conn.execute(
            "UPDATE agents_meta SET last_turn_fatal_at = now() - interval '20 minutes' "
            "WHERE id = %s",
            (agent_id,),
        )
        db_conn.commit()
        await host.reap_corpses()
    finally:
        await host.aclose()

    snap = select_one(db_conn, agent_id, catalog=None, default_model="deepseek-v4-flash")
    assert snap is not None
    assert (snap.status.value, snap.harness_exit_code) == ("terminated", None)
    assert snap.last_turn_fatal_at is not None
    reason = snap.last_turn_fatal_reason or ""
    assert proxy_val not in reason
    assert bearer_val not in reason
    assert "proxy connect failed" in reason and "u:***@127.0.0.1:7890" in reason


_FIXTURE_SK_SECRET = "sk-" + "fixture-key-0002"


def _server_error_deliver(
    inputs: Sequence[HarnessInput], queue: asyncio.Queue[BridgeEvent | None]
) -> None:
    del inputs
    queue.put_nowait(
        TurnCompleted(
            turn_id="t1",
            session_id="sess-1",
            text="",
            subtype="success",
            is_error=True,
            interrupted=False,
            stop_reason="stop_sequence",
            num_turns=1,
            duration_ms=10,
            usage=Usage(input_tokens=1, output_tokens=1),
            cost_usd=None,
            cumulative_cost_usd=None,
            permission_denials=(),
            errors=(f"API Error: 500 upstream failure for {_FIXTURE_SK_SECRET}",),
            error_code="server_error",
            generation=1,
        )
    )


def _write_claude_record(tmp_path: Path, home: Path, agent_id: int) -> None:
    workspace = workspace_dir(agent_id, home=home)
    project_dir = tmp_path / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "sess-1.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "11111111-1111-4111-8111-111111111111",
                "timestamp": "2026-11-19T06:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nok"}],
                },
            }
        )
        + "\n"
    )


def _succeed_deliver(tmp_path: Path, home: Path, agent_id: int) -> Any:
    def _deliver(inputs: Sequence[HarnessInput], queue: asyncio.Queue[BridgeEvent | None]) -> None:
        keys = tuple(i.key for i in inputs)
        _write_claude_record(tmp_path, home, agent_id)
        queue.put_nowait(TurnStarted("t2", TurnOrigin.INPUT, keys, 1))
        for key in keys:
            queue.put_nowait(InputInContext(key, "t2", 1))
        queue.put_nowait(
            TurnCompleted(
                turn_id="t2",
                session_id="sess-1",
                text="MEIVA_DISPLAY_TO_USER\nok",
                subtype="success",
                is_error=False,
                interrupted=False,
                stop_reason="end_turn",
                num_turns=1,
                duration_ms=10,
                usage=Usage(input_tokens=5, output_tokens=2),
                cost_usd=None,
                cumulative_cost_usd=None,
                permission_denials=(),
                generation=1,
            )
        )

    return _deliver


async def test_first_turn_stream_fault_reaps_closes_child_records_exit_and_clears_on_recovery(
    tmp_path: Path,
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    database: Database,
    event_bus: EventBus,
    rig: Rig,
) -> None:
    agent_id = 702
    base_policy = configured_policy()
    policy = replace(base_policy, environ={**base_policy.environ, "HOME": str(tmp_path)})
    checkpointer = await build_checkpointer(aops_pool, checkpoint_interval=1)
    graph = build_graph(
        checkpointer, ExtensionRegistry(), parent=live_parent_facts(), rng=seeded_rng(0)
    )
    host = rig.host(
        {agent_id: Row(status="idling", harness="claude_code")},
        graph,
        catalog=None,
        policy=policy,
        checkpointer=checkpointer,
        workload_pool=aops_pool,
        control_pool=aops_pool,
        bus=event_bus,
    )
    failing_session = _ScriptedHarnessSession(exit_code=1, on_deliver=_server_error_deliver)
    await _pin_cached_bridge(host, aops_pool, agent_id, _bridge_for(failing_session, agent_id))
    insert_inbound_message(
        db_conn, agent_id, "first task", "agent:1", bus=event_bus, database=database
    )

    try:
        await asyncio.wait_for(host.run_turn(agent_id), 15)
        await host._sessions.join(agent_id)
        db_conn.execute(
            "UPDATE agents_meta SET last_turn_fatal_at = now() - interval '20 minutes' "
            "WHERE id = %s",
            (agent_id,),
        )
        db_conn.commit()
        await host.reap_corpses()
        await asyncio.sleep(0.05)

        assert failing_session.closed
        snap = select_one(db_conn, agent_id, catalog=None, default_model="deepseek-v4-flash")
        assert snap is not None
        assert (snap.status.value, snap.harness_exit_code) == ("terminated", 1)
        assert snap.last_turn_fatal_reason is not None
        assert "server_error" in snap.last_turn_fatal_reason
        assert "upstream failure" in snap.last_turn_fatal_reason
        assert _FIXTURE_SK_SECRET not in snap.last_turn_fatal_reason

        # meiva:note
        # Resurrect clears death diagnostics; a subsequent healthy turn stays clean.
        await host._sessions.join(agent_id)
        with db_conn.cursor() as cur:
            _ = transition_terminated_to_unclaimed_idling(
                cur, agent_id, trigger_inbound_id=None, trigger_inbound_kind=None
            )
        db_conn.commit()
        resurrected = select_one(db_conn, agent_id, catalog=None, default_model="deepseek-v4-flash")
        assert resurrected is not None
        assert (
            resurrected.last_turn_fatal_at,
            resurrected.last_turn_fatal_reason,
            resurrected.harness_exit_code,
        ) == (None, None, None)

        healthy_session = _ScriptedHarnessSession(
            exit_code=0, on_deliver=_succeed_deliver(tmp_path, host._home, agent_id)
        )
        await _pin_cached_bridge(host, aops_pool, agent_id, _bridge_for(healthy_session, agent_id))
        insert_inbound_message(
            db_conn, agent_id, "retry after fix", "user", bus=event_bus, database=database
        )
        await asyncio.wait_for(host.run_turn(agent_id), 15)
        after_ok = select_one(db_conn, agent_id, catalog=None, default_model="deepseek-v4-flash")
        assert after_ok is not None
        assert (after_ok.last_turn_fatal_at, after_ok.last_turn_fatal_reason) == (None, None)
    finally:
        await host.aclose()


async def test_stream_crash_records_exit_code_immediately_without_waiting_for_reap(
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    database: Database,
    event_bus: EventBus,
    rig: Rig,
) -> None:
    agent_id = 703
    checkpointer = await build_checkpointer(aops_pool, checkpoint_interval=1)
    graph = build_graph(
        checkpointer, ExtensionRegistry(), parent=live_parent_facts(), rng=seeded_rng(0)
    )
    host = rig.host(
        {agent_id: Row(status="idling", harness="claude_code")},
        graph,
        catalog=None,
        policy=configured_policy(),
        checkpointer=checkpointer,
        workload_pool=aops_pool,
        control_pool=aops_pool,
        bus=event_bus,
    )

    def _stream_drop(
        inputs: Sequence[HarnessInput], queue: asyncio.Queue[BridgeEvent | None]
    ) -> None:
        del inputs
        queue.put_nowait(SessionFailed(error="session stream failed: EOF from proxy"))

    session = _ScriptedHarnessSession(exit_code=7, on_deliver=_stream_drop)
    await _pin_cached_bridge(host, aops_pool, agent_id, _bridge_for(session, agent_id))
    insert_inbound_message(
        db_conn, agent_id, "first task", "agent:1", bus=event_bus, database=database
    )

    try:
        await asyncio.wait_for(host.run_turn(agent_id), 15)
        await asyncio.sleep(0.05)
        snap = select_one(db_conn, agent_id, catalog=None, default_model="deepseek-v4-flash")
        assert snap is not None
        assert snap.harness_exit_code == 7
        assert snap.last_turn_fatal_at is not None
        assert snap.last_turn_fatal_reason is not None
        assert "EOF from proxy" in snap.last_turn_fatal_reason
    finally:
        await host.aclose()


@pytest.mark.parametrize("trigger", ["maintenance", "wake"])
async def test_host_retires_a_single_expired_bridge(
    wired_with: BuildWith, event_bus: EventBus, aops_pool: AsyncConnectionPool[Any], trigger: str
) -> None:
    agent_id = 1
    timers = ManualTimers()
    policy = configured_policy(clock_factory=lambda: clock_over(timers))
    graph = GatedGraph()
    graph.release.set()
    host, _, _ = wired_with(
        {agent_id: Row(status="idling", harness="claude_code")}, graph, policy=policy
    )
    session = _ScriptedHarnessSession()
    bridge = _bridge_for(session, agent_id)
    session.background = BackgroundWork((BackgroundItem(BackgroundKind.CRON, "fixture job"),))
    _ = await bridge.ensure()
    await _pin_cached_bridge(host, aops_pool, agent_id, bridge)
    scheduler = TurnScheduler(host.run_turn, timers=timers)
    expire = policy.cache.external_harness_idle_ttl_seconds + 1
    try:
        await host.run_turn(agent_id)
        original = host._runtimes[agent_id]
        timers.advance(expire)
        if trigger == "maintenance":
            scanned = asyncio.Event()

            async def scan() -> list[int]:
                wakes = await host.pending_inbound_wakes()
                scanned.set()
                return wakes

            dispatcher = InboundWakeDispatcher(
                event_bus, scheduler, pending_scan=scan, timers=timers, scan_interval_s=0.01
            )
            async with asyncio.TaskGroup() as tasks:
                listener = tasks.create_task(dispatcher.run())
                try:
                    await asyncio.wait_for(scanned.wait(), 5)
                    assert host._runtimes[agent_id] is original
                    session.background = BackgroundWork()
                    timers.advance(1)
                    await poll_until_async(lambda: session.closed, timeout=5)
                    assert host._runtimes == {}
                    assert host.stats.turns_started == 1
                finally:
                    _ = listener.cancel()
        else:
            await host.run_turn(agent_id)
            assert host._runtimes[agent_id] is original
            session.background = BackgroundWork()
            timers.advance(expire)
            await host.run_turn(agent_id)
            assert host._runtimes[agent_id] is not original
            assert session.closed
            assert (host.stats.cache_hits, host.stats.cache_misses) == (2, 1)
    finally:
        await scheduler.aclose()
        await host.aclose()


@pytest.mark.parametrize("harness", [Harness.ANTIGRAVITY, Harness.CODEX, Harness.CLAUDE_CODE])
async def test_authentication_fault_blocks_admission_and_retires_original_session(
    harness: Harness,
    wired_with: BuildWith,
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    event_bus: EventBus,
    database: Database,
) -> None:
    agent_id = 701
    graph = GatedGraph()
    host, _, _ = wired_with({agent_id: Row(status="idling", harness=harness.value)}, graph)
    submitted: list[HarnessInput] = []

    def fail(inputs: Sequence[HarnessInput], events: asyncio.Queue[BridgeEvent | None]) -> None:
        submitted.extend(inputs)
        events.put_nowait(
            TurnCompleted(
                turn_id="auth-rejected",
                session_id="sess-1",
                text="",
                subtype="success",
                is_error=True,
                interrupted=False,
                stop_reason=None,
                num_turns=1,
                duration_ms=5,
                usage=Usage(input_tokens=1, output_tokens=0),
                cost_usd=None,
                cumulative_cost_usd=None,
                permission_denials=(),
                api_error_status=401,
                generation=1,
            )
        )

    session = _ScriptedHarnessSession(on_deliver=fail)
    await _pin_cached_bridge(host, aops_pool, agent_id, _bridge_for(session, agent_id, harness))
    insert_inbound_message(
        db_conn, agent_id, "original input", "user", bus=event_bus, database=database
    )

    try:
        await asyncio.wait_for(host.run_turn(agent_id), 10)
        assert session.closed
        assert not graph.entered.is_set()
        assert len(submitted) == 1
        assert submitted[0].accepted_input_watermark > 0
        assert db_conn.execute(
            "SELECT status, last_permanent_reject_reason, last_turn_fatal_at "
            "FROM agents_meta WHERE id=%s",
            (agent_id,),
        ).fetchone() == ("idling", "harness_authentication", None)
        assert db_conn.execute(
            "SELECT status, payload->>'harness_input_key', payload->>'harness_reconcile_deferred' "
            "FROM inbound_messages WHERE agent_id=%s AND kind='chat'",
            (agent_id,),
        ).fetchone() == ("claimed", submitted[0].key, "true")
    finally:
        await host.aclose()


@pytest.mark.parametrize("harness", [Harness.ANTIGRAVITY, Harness.CODEX, Harness.CLAUDE_CODE])
async def test_host_steers_and_presents_provider_wake_without_a_graph(
    harness: Harness,
    wired_with: BuildWith,
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    event_bus: EventBus,
    database: Database,
) -> None:
    agent_id = 702
    graph = GatedGraph()
    host, _, _ = wired_with({agent_id: Row(status="idling", harness=harness.value)}, graph)
    submissions: asyncio.Queue[HarnessInput] = asyncio.Queue()

    def submit(inputs: Sequence[HarnessInput], events: asyncio.Queue[BridgeEvent | None]) -> None:
        [input_] = inputs
        if submissions.empty() and "initial" in input_.text:
            events.put_nowait(TurnStarted("foreground", TurnOrigin.INPUT, (input_.key,), 1))
        events.put_nowait(InputInContext(input_.key, "foreground", 1))
        submissions.put_nowait(input_)

    def settled(turn_id: str) -> TurnCompleted:
        return TurnCompleted(
            turn_id=turn_id,
            session_id="sess-1",
            text="",
            subtype="success",
            is_error=False,
            interrupted=True,
            stop_reason=None,
            num_turns=1,
            duration_ms=5,
            usage=Usage(input_tokens=1, output_tokens=0),
            cost_usd=None,
            cumulative_cost_usd=None,
            permission_denials=(),
            generation=1,
        )

    session = _ScriptedHarnessSession(on_deliver=submit)
    bridge = _bridge_for(session, agent_id, harness)
    await _pin_cached_bridge(host, aops_pool, agent_id, bridge)
    insert_inbound_message(db_conn, agent_id, "initial", "user", bus=event_bus, database=database)
    run = asyncio.create_task(host.run_turn(agent_id))
    try:
        first = await asyncio.wait_for(submissions.get(), 5)
        insert_inbound_message(db_conn, agent_id, "steer", "user", bus=event_bus, database=database)
        host.notify_inbound(agent_id)
        second = await asyncio.wait_for(submissions.get(), 5)
        assert 0 < first.accepted_input_watermark < second.accepted_input_watermark
        session.interrupt_terminal = settled("foreground")
        stop = insert_inbound_message(
            db_conn, agent_id, "stop", "user", kind="interrupt", bus=event_bus, database=database
        )
        host.notify_inbound(agent_id)
        await asyncio.wait_for(run, 6)
        assert session.interrupt_calls == 1
        assert db_conn.execute(
            "SELECT status,payload->'external_stop'->>'state', "
            "payload->'external_stop'->'cancel'->>'settled' FROM inbound_messages WHERE id=%s",
            (stop,),
        ).fetchone() == ("done", "stopped", "true")

        session._queue.put_nowait(TurnStarted("provider-wake", TurnOrigin.HARNESS, (), 1))
        session._queue.put_nowait(settled("provider-wake"))
        await poll_until_async(lambda: bridge.has_unpresented_turn)
        await asyncio.wait_for(host.run_turn(agent_id), 5)
        assert not graph.entered.is_set()
        assert submissions.empty()
        assert db_conn.execute(
            "SELECT content, status FROM inbound_messages "
            "WHERE agent_id=%s AND kind='chat' ORDER BY id",
            (agent_id,),
        ).fetchall() == [("initial", "done"), ("steer", "done")]
    finally:
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
        await host.aclose()


async def test_quota_abort_stops_and_alerts_then_a_new_message_resumes_the_agent(
    tmp_path: Path,
    wired_with: BuildWith,
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    event_bus: EventBus,
    event_tap: EventTap,
    database: Database,
) -> None:
    agent_id = 703
    graph = GatedGraph()
    policy = configured_policy(harness_environ={"HOME": str(tmp_path)})
    host, _, _ = wired_with(
        {agent_id: Row(status="idling", harness="claude_code")}, graph, policy=policy
    )

    def quota(inputs: Sequence[HarnessInput], _: asyncio.Queue[BridgeEvent | None]) -> None:
        raise InputsNotWrittenError(
            "You've hit your limit · resets Nov 23", frozenset(item.key for item in inputs)
        )

    first = _ScriptedHarnessSession(on_deliver=quota)
    second = _ScriptedHarnessSession(on_deliver=_succeed_deliver(tmp_path, host._home, agent_id))
    sessions = iter((first, second))
    bridge = HarnessBridge(
        Harness.CLAUDE_CODE,
        agent_id,
        lambda _handle: next(sessions),
        timestamp_prefix=lambda: "",
        machine="this-box",
        registration_ttl_seconds=60.0,
        clock=system_clock(),
        handle_rng=SecureRandom(seeded_rng(1)),
        controller_pid=100,
    )
    await _pin_cached_bridge(host, aops_pool, agent_id, bridge)
    input_id = insert_inbound_message(
        db_conn, agent_id, "do the work", "user", bus=event_bus, database=database
    )
    try:
        await asyncio.wait_for(host.run_turn(agent_id), 10)
        assert first.closed and not graph.entered.is_set()
        assert db_conn.execute(
            "SELECT status, last_turn_fatal_at, permanent_reject_streak, "
            "last_permanent_reject_reason, wake_suppressed_until FROM agents_meta WHERE id=%s",
            (agent_id,),
        ).fetchone() == ("idling", None, 1, HALT_REASON_QUOTA_EXHAUSTED, None)
        assert db_conn.execute(
            "SELECT status FROM inbound_messages WHERE id=%s", (input_id,)
        ).fetchone() == ("pending",)
        [error] = await event_tap.events("error")
        assert "quota exhausted" in error["content"]
        await asyncio.wait_for(host.run_turn(agent_id), 10)
        assert bridge.session_id is None

        insert_inbound_message(
            db_conn, agent_id, "quota is reset, go on", "user", bus=event_bus, database=database
        )
        await asyncio.wait_for(host.run_turn(agent_id), 10)
        assert db_conn.execute(
            "SELECT permanent_reject_streak, last_permanent_reject_reason FROM agents_meta WHERE id=%s",
            (agent_id,),
        ).fetchone() == (0, None)
        assert db_conn.execute(
            "SELECT status FROM inbound_messages WHERE id=%s", (input_id,)
        ).fetchone() == ("done",)
    finally:
        await host.aclose()


@pytest.mark.parametrize("harness", list(Harness))
async def test_host_settles_input_once_across_runtimes(
    harness: Harness,
    tmp_path: Path,
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    database: Database,
    event_bus: EventBus,
    rig: Rig,
) -> None:
    agent_id = 705
    native = harness is Harness.MEIVA
    saver = await build_checkpointer(aops_pool, checkpoint_interval=1)
    graph = build_graph(saver, ExtensionRegistry(), parent=live_parent_facts(), rng=seeded_rng(0))
    host = rig.host(
        {agent_id: Row(status="idling", harness=harness.value)},
        graph,
        catalog=None,
        policy=configured_policy(
            llm_override=scripted_model.OVERRIDE if native else "", user_home=tmp_path
        ),
        checkpointer=saver,
        workload_pool=aops_pool,
        control_pool=aops_pool,
        bus=event_bus,
    )
    script = scripted_model.Script(steps=[scripted_model.Step()])
    submissions: list[str] = []

    def deliver(inputs: Sequence[HarnessInput], events: asyncio.Queue[BridgeEvent | None]) -> None:
        [input_] = inputs
        submissions.append(input_.key)
        events.put_nowait(TurnStarted("foreground", TurnOrigin.INPUT, (input_.key,), 1))
        events.put_nowait(InputInContext(input_.key, "foreground", 1))
        events.put_nowait(
            TurnCompleted(
                turn_id="foreground",
                session_id="sess-1",
                text="",
                subtype="success",
                is_error=False,
                interrupted=True,
                stop_reason="cancelled",
                num_turns=1,
                duration_ms=5,
                usage=Usage(input_tokens=1, output_tokens=1),
                cost_usd=None,
                cumulative_cost_usd=None,
                permission_denials=(),
                generation=1,
            )
        )

    scripted_model.SCRIPTS[agent_id] = script
    try:
        if not native:
            peer = _ScriptedHarnessSession(on_deliver=deliver)
            await _pin_cached_bridge(
                host, aops_pool, agent_id, _bridge_for(peer, agent_id, harness)
            )
        row = insert_inbound_message(
            db_conn, agent_id, "original input", "user", bus=event_bus, database=database
        )
        await asyncio.wait_for(host.run_turn(agent_id), 15)
        await asyncio.wait_for(host.run_turn(agent_id), 15)

        assert db_conn.execute(
            "SELECT id, status FROM inbound_messages WHERE agent_id=%s AND kind='chat'", (agent_id,)
        ).fetchall() == [(row, "done")]
        assert db_conn.execute(
            "SELECT status, last_turn_fatal_at FROM agents_meta WHERE id=%s", (agent_id,)
        ).fetchone() == ("idling", None)
        checkpoint = db_conn.execute(
            "SELECT EXISTS (SELECT 1 FROM checkpoints WHERE thread_id=%s)", (str(agent_id),)
        ).fetchone()
        assert checkpoint == (native,)
        assert (script.calls, len(submissions)) == ((1, 0) if native else (0, 1))
    finally:
        scripted_model.SCRIPTS.pop(agent_id, None)
        await host.aclose()
