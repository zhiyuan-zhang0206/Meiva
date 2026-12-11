from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.tests.ownership_support import admit_owner, agent_row
from agent.runtime.external.tests.harness_support import (
    FakeEngine,
    PauseAfterReservationPool,
    RuntimeFixture,
    completed,
    in_a_turn,
    insert_row,
    read_recorded_items,
    rejecting,
    row_status,
    silent_engine,
    wait_until,
)
from agent.runtime.external.tests.harness_support import (
    harness_runtime as harness_runtime,
)
from agent.runtime.external.tests.harness_support import (
    hosted_resources as hosted_resources,
)
from base import paths
from base.agents.context import MeivaContext
from base.agents.incarnation.restart_transition import RestartTransition
from base.agents.model.birth_config import (
    EXTERNAL_PREPARATION_BIRTH_VERSION,
    EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
)
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.tests.configuration import defaults, fixture_slices
from base.db.code_version_gate import ProcessDbGate
from base.host.env.agent_slices import AgentSlices
from base.lm.harness import (
    AssistantText,
    BridgeEvent,
    HarnessBridge,
    HarnessCause,
    HarnessInput,
    InputInContext,
    Reconciliation,
    SessionStarted,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.lm.harness.handoff import instructions_path
from base.lm.harness.tests.roots import bridge_root_values
from base.log.tests.log_records import LogRecords
from base.native_process.stop_timing import RESTART_INTERRUPT_GRACE_S
from base.packages.plugins.extensions import ExtensionRegistry, PluginContributions, PromptSection
from services.agent_runner.agent_host import TurnOutcome
from services.agent_runner.agent_host.lifecycle.external_driver import drive_external
from services.agent_runner.agent_host.scheduling.pending_wakes import scan_rows

_REPLY = "MEIVA_DISPLAY_TO_USER\nthe timer fired"


def _own_turn(turn_id: str, cause: HarnessCause, reply: str = _REPLY) -> list[BridgeEvent]:
    return [
        TurnStarted(turn_id, TurnOrigin.HARNESS, (), 1, cause=cause),
        AssistantText(turn_id, reply),
        completed(turn_id, reply),
    ]


async def _timeline(pool: AsyncConnectionPool, agent_id: int) -> list[tuple[str, str]]:
    async with pool.connection() as conn:
        items = await read_recorded_items(conn, agent_id)
    return [(item.kind, str(item.payload)) for item in items]


def _external_agent(conn: psycopg.Connection, harness: str = "antigravity") -> int:
    agent_id = agent_row(conn)
    _ = conn.execute(
        "UPDATE agents_meta "
        "SET harness=%s, birth_config=jsonb_build_object(%s::text, %s::integer) "
        "WHERE id=%s",
        (
            harness,
            EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
            EXTERNAL_PREPARATION_BIRTH_VERSION,
            agent_id,
        ),
    )
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id, seq, harness, switched_by) "
        "VALUES (%s, 0, %s, 'birth') "
        "ON CONFLICT (agent_id, seq) DO UPDATE SET harness=EXCLUDED.harness",
        (agent_id, harness),
    )
    conn.commit()
    return agent_id


async def _drive(
    ctx: MeivaContext,
    agent_id: int,
    pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    *,
    wake_resumed: Callable[[int], object] = lambda _aid: None,
    blocked_retry_waits: Sequence[float] = (15.0,),
) -> TurnOutcome:
    owner = ctx.original_incarnation or await admit_owner(pool, agent_id, database_gate)

    async def join_session(_aid: int) -> None:
        return None

    return await drive_external(
        agent_id,
        replace(ctx, original_incarnation=owner),
        control_pool=pool,
        drop_agent=lambda _aid: None,
        wake_resumed=wake_resumed,
        join_session=join_session,
        blocked_retry_waits=blocked_retry_waits,
    )


def _open_protocol_turn(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
    keys = tuple(i.key for i in inputs)
    return [
        TurnStarted("held", TurnOrigin.INPUT, keys, 1),
        *(InputInContext(key, "held", 1) for key in keys),
    ]


async def test_reservation_lock_timeout_preserves_pending_input_and_the_active_turn(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    agent_id = _external_agent(db_conn)
    aops_pool.timeout = 0.25
    first = insert_row(db_conn, agent_id, "chat", "user", "first request")
    engine = silent_engine()
    ctx = harness_runtime(engine, agent_id=agent_id)

    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        node = tasks.create_task(_drive(ctx, agent_id, aops_pool, database_gate))
        await engine.wait_deliveries(1)
        first_key = engine.delivered[0][0].key
        engine.emit(
            TurnStarted("first", TurnOrigin.INPUT, (first_key,), 1),
            InputInContext(first_key, "first", 1),
        )
        await wait_until(lambda: row_status(db_conn, first) == "done", "first input accepted")
        queued = insert_row(db_conn, agent_id, "chat", "user", "arrived during work")
        with db_conn.transaction():
            _ = db_conn.execute("SELECT id FROM agents_meta WHERE id=%s FOR UPDATE", (agent_id,))
            engine.notify_inbound()
            await wait_until(
                lambda: bool(loguru_records.extras(message="inbox reservation hit a lock timeout")),
                "reservation timed out while the owner row was locked",
            )
            pending = db_conn.execute(
                "SELECT status, claimed_at FROM inbound_messages WHERE id=%s", (queued,)
            ).fetchone()
            assert pending == ("pending", None)
            assert not node.done()
        engine.emit(completed("first", "MEIVA_DISPLAY_TO_USER\nfirst answer"))
        await engine.wait_deliveries(2)
        second_key = engine.delivered[1][0].key
        engine.emit(
            TurnStarted("second", TurnOrigin.INPUT, (second_key,), 1),
            InputInContext(second_key, "second", 1),
            completed("second", "MEIVA_DISPLAY_TO_USER\nsecond answer"),
        )
        outcome = await node

    assert outcome.completed_idle and not outcome.crashed
    assert len(engine.delivered) == 2
    assert "first request" in engine.delivered[0][0].text
    assert "arrived during work" in engine.delivered[1][0].text
    assert row_status(db_conn, queued) == "done"


async def test_control_claim_lock_timeout_preserves_the_external_turn(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    agent_id = _external_agent(db_conn)
    aops_pool.timeout = 0.25
    owner = await admit_owner(aops_pool, agent_id, database_gate)
    control = insert_row(db_conn, agent_id, "compact_request", "user", "control before chat")
    chat = insert_row(db_conn, agent_id, "chat", "user", "reply after the row lock")
    engine = FakeEngine(reply=_REPLY)
    ctx = replace(harness_runtime(engine, agent_id=agent_id), original_incarnation=owner)

    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        with db_conn.transaction():
            _ = db_conn.execute("SELECT id FROM agents_meta WHERE id=%s FOR UPDATE", (agent_id,))
            node = tasks.create_task(_drive(ctx, agent_id, aops_pool, database_gate))
            await wait_until(
                lambda: bool(loguru_records.extras(message="inbound claim hit a lock timeout")),
                "control claim timed out while the owner row was locked",
            )
            assert not node.done()
            assert db_conn.execute(
                "SELECT status, claimed_at FROM inbound_messages WHERE id=%s", (control,)
            ).fetchone() == ("pending", None)
        outcome = await node

    assert outcome.completed_idle and not outcome.crashed
    assert row_status(db_conn, control) == "done"
    assert row_status(db_conn, chat) == "done"
    [batch] = engine.delivered
    assert len(batch) == 1
    assert "reply after the row lock" in batch[0].text
    timeline = await _timeline(aops_pool, agent_id)
    assert sum(kind == "agent_chat" and "the timer fired" in body for kind, body in timeline) == 1
    assert not any(kind == "fault" for kind, _ in timeline)


@pytest.mark.parametrize("source", ["user", "system:restart"])
async def test_antigravity_protocol_restart_wakes_with_a_continuation(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
    source: str,
) -> None:
    agent = _external_agent(db_conn)
    _ = insert_row(db_conn, agent, "chat", "user", "start the original task")
    first = FakeEngine(script=_open_protocol_turn)
    first_ctx = harness_runtime(first, agent_id=agent)
    woke: list[int] = []
    immediate = source == "user"
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(
            _drive(
                first_ctx,
                agent,
                aops_pool,
                database_gate,
                wake_resumed=woke.append if immediate else lambda _aid: None,
            )
        )
        await first.wait_deliveries(1)
        payload = json.dumps(RestartTransition("antigravity", {}).payload()) if immediate else None
        restart = insert_row(db_conn, agent, "restart", source, "operator restart marker", payload)
        _ = db_conn.execute(
            "UPDATE inbound_messages SET created_at=now()-make_interval(secs=>%s) WHERE id=%s",
            (RESTART_INTERRUPT_GRACE_S + 1, restart),
        )
        db_conn.commit()
    assert row_status(db_conn, restart) == "done"
    assert (woke if immediate else await scan_rows(aops_pool, "claim-test")) == [agent]

    successor = FakeEngine(reply="MEIVA_DISPLAY_TO_USER\nOriginal task continued.")
    assert (
        await _drive(harness_runtime(successor, agent_id=agent), agent, aops_pool, database_gate)
    ).completed_idle
    [[delivered]] = successor.delivered
    assert "while your turn was unfinished: operator restart marker" in delivered.text
    assert [
        row[:2]
        for row in db_conn.execute(
            "SELECT kind,status FROM inbound_messages WHERE agent_id=%s ORDER BY id",
            (agent,),
        ).fetchall()
    ] == [("chat", "done"), ("restart", "done"), ("system_note", "done")]


async def test_restart_supersedes_continuation_reserved_before_submission(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
) -> None:
    agent = _external_agent(db_conn)
    previous = insert_row(
        db_conn,
        agent,
        "system_note",
        "user",
        "previous continuation",
        json.dumps({"note_tag": "lifecycle_restart", "restart_continuation": True}),
    )
    chat = insert_row(db_conn, agent, "chat", "user", "keep this queued chat")
    paused_pool = PauseAfterReservationPool(aops_pool, previous)
    prior_bridge = FakeEngine()
    ctx = replace(harness_runtime(prior_bridge, agent_id=agent), ops_pool=paused_pool)
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(_drive(ctx, agent, aops_pool, database_gate))
        _ = await paused_pool.reserved.wait()
        assert row_status(db_conn, previous) == "claimed"
        restart = insert_row(
            db_conn,
            agent,
            "restart",
            "user",
            "latest continuation",
            json.dumps(RestartTransition("antigravity", {}).payload()),
        )
        paused_pool.proceed.set()

    assert prior_bridge.delivered == []
    assert row_status(db_conn, restart) == "done"
    assert row_status(db_conn, previous) == "done"
    assert row_status(db_conn, chat) == "pending"
    successor = FakeEngine()
    _ = await _drive(harness_runtime(successor, agent_id=agent), agent, aops_pool, database_gate)
    [[delivered]] = successor.delivered
    assert "while your turn was unfinished: latest continuation" in delivered.text
    assert "previous continuation" not in delivered.text
    assert "keep this queued chat" in delivered.text


@pytest.mark.parametrize("refused_first", [False, True])
async def test_a_message_followed_by_a_stop_is_delivered_and_then_the_stop_is_taken(
    refused_first: bool,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
    machine_identity: MachineIdentityReader,
) -> None:
    agent_id = _external_agent(db_conn)
    message = insert_row(db_conn, agent_id, "chat", "user", "work")
    attempts = 0
    stops: list[int] = []

    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        nonlocal attempts
        attempts += 1
        if refused_first and attempts == 1:
            stops.append(insert_row(db_conn, agent_id, "interrupt", "user", ""))
            return rejecting()(inputs)
        return in_a_turn([i.key for i in inputs], "MEIVA_DISPLAY_TO_USER\nok")

    engine = FakeEngine(script=script)
    if not refused_first:
        stops.append(insert_row(db_conn, agent_id, "interrupt", "user", ""))
    ctx = replace(harness_runtime(engine, agent_id=agent_id), machine=machine_identity)

    async with asyncio.timeout(30):
        outcome = await _drive(ctx, agent_id, aops_pool, database_gate)

    if refused_first:
        assert not outcome.completed_idle
        assert row_status(db_conn, message) == "pending"
        assert row_status(db_conn, stops[0]) == "claimed"
    else:
        assert outcome.completed_idle
        assert row_status(db_conn, message) == "done"
        assert row_status(db_conn, stops[0]) == "done"


async def test_a_timer_turn_while_the_agent_is_idle_is_entered_and_shown(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = _external_agent(db_conn)
    engine = FakeEngine()
    engine.own_turn_events = _own_turn("w1", HarnessCause.SCHEDULED_WAKE)
    ctx = harness_runtime(engine, agent_id=agent_id)

    async with asyncio.timeout(30):
        outcome = await _drive(ctx, agent_id, aops_pool, database_gate)

    timeline = await _timeline(aops_pool, agent_id)
    chats = [payload for kind, payload in timeline if kind == "agent_chat"]
    markers = [payload for kind, payload in timeline if kind == "system_marker"]
    assert outcome.completed_idle
    assert engine.delivered == []
    assert markers == ["status:Synthetic background wake"]
    assert [text for text in chats if "the timer fired" in text] != []
    assert len(chats) == 1
    second = await _drive(ctx, agent_id, aops_pool, database_gate)
    assert not second.completed_idle


def _blocked_turn(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
    keys = tuple(i.key for i in inputs)
    return [
        TurnStarted("blocked", TurnOrigin.INPUT, keys, 1),
        *(InputInContext(key, "blocked", 1) for key in keys),
        TurnCompleted(
            turn_id="blocked",
            session_id=None,
            text="",
            subtype="success",
            is_error=True,
            interrupted=False,
            stop_reason=None,
            num_turns=1,
            duration_ms=1,
            usage=Usage(input_tokens=1, output_tokens=0),
            cost_usd=None,
            cumulative_cost_usd=None,
            permission_denials=(),
            api_error_status=403,
            errors=("Please run /login · API Error: 403 Request not allowed",),
            error_code="authentication_failed",
            generation=1,
        ),
    ]


@pytest.mark.parametrize("blocked_attempts", [2, 4])
async def test_a_blocked_request_is_retried_with_backoff_until_the_egress_returns_or_the_waits_run_out(
    blocked_attempts: int,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = _external_agent(db_conn, harness="claude_code")
    chat_id = insert_row(db_conn, agent_id, "chat", "user", "please check this")
    attempts: list[int] = []

    def script(inputs: Sequence[HarnessInput]) -> Sequence[BridgeEvent]:
        attempts.append(len(attempts) + 1)
        if len(attempts) <= blocked_attempts:
            return _blocked_turn(inputs)
        return in_a_turn([i.key for i in inputs], _REPLY)

    engine = FakeEngine(script=script)
    ctx = harness_runtime(engine, agent_id=agent_id)

    async with asyncio.timeout(30):
        outcome = await _drive(
            ctx, agent_id, aops_pool, database_gate, blocked_retry_waits=(0.01, 0.01, 0.01)
        )

    retry_prompts = [
        batch[0].key
        for batch in engine.delivered
        if batch[0].key.startswith("request-blocked-retry")
    ]
    if blocked_attempts <= 3:
        assert not outcome.aborted
        assert attempts == [1, 2, 3]
        assert len(retry_prompts) == 2
        assert row_status(db_conn, chat_id) == "done"
    else:
        assert outcome.aborted
        assert attempts == [1, 2, 3, 4]
        assert outcome.fatal_reason is None and outcome.failure_report is None


@pytest.mark.parametrize("with_chat", [False, True])
async def test_fork_behind_passive_note_enters_and_settles_the_harness(
    with_chat: bool,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = _external_agent(db_conn)
    note = insert_row(
        db_conn,
        agent_id,
        "system_note",
        "system",
        "passive recovery note",
        payload='{"passive": true, "note_tag": "lifecycle_restart"}',
    )
    control = insert_row(db_conn, agent_id, "fork", "agent:42", "")
    chat = insert_row(db_conn, agent_id, "chat", "user", "continue work") if with_chat else None
    engine = silent_engine()
    ctx = harness_runtime(engine, agent_id=agent_id)

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        driver = tasks.create_task(_drive(ctx, agent_id, aops_pool, database_gate))
        await wait_until(lambda: bool(engine.delivered), "fork delivery")
        [[sent]] = engine.delivered
        assert "passive recovery note" in sent.text
        if chat is not None:
            assert sent.text.index("passive recovery note") < sent.text.index("continue work")
        engine.emit(*in_a_turn([sent.key], "MEIVA_DISPLAY_TO_USER\ncontinued"))
        outcome = await driver

    assert outcome.completed_idle
    assert len(engine.delivered) == 1
    assert row_status(db_conn, control) == "done"
    assert row_status(db_conn, note) == "done"
    if chat is not None:
        assert row_status(db_conn, chat) == "done"


@pytest.mark.parametrize("orphaned", [True, False])
async def test_drive_external_enters_for_an_orphaned_claim_even_with_nothing_queued(
    orphaned: bool,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = _external_agent(db_conn)
    engine = FakeEngine()
    row: int | None = None
    if orphaned:
        row = insert_row(db_conn, agent_id, "chat", "user", "handed over before the restart")
        key = f"inbound-{row}"
        _ = db_conn.execute(
            "UPDATE inbound_messages "
            "SET status='claimed', claimed_at=now(), "
            "payload=jsonb_build_object('harness_input_key', %s::text) "
            "WHERE id=%s",
            (key, row),
        )
        db_conn.commit()
        engine.records = {key: Reconciliation.IN_CONTEXT}
    ctx = harness_runtime(engine, agent_id=agent_id)

    async with asyncio.timeout(30):
        outcome = await _drive(ctx, agent_id, aops_pool, database_gate)

    assert outcome.completed_idle is orphaned
    assert bool(engine.reconciled) is orphaned
    if row is not None:
        assert row_status(db_conn, row) == "done"


class _StubSession:
    def __init__(self, session_id: str) -> None:
        self._session_id: str | None = None
        self._target_session_id = session_id
        self._generation = 1
        self._queue: asyncio.Queue[BridgeEvent | None] = asyncio.Queue()
        self.delivered: list[list[HarnessInput]] = []
        self._turn = 0

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def exit_code(self) -> int | None:
        return None

    async def start(self, *, resume: str | None = None) -> None:
        del resume
        self._session_id = self._target_session_id
        self._queue.put_nowait(SessionStarted(self._target_session_id, "test-model", None))

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        self.delivered.append(list(inputs))
        self._turn += 1
        turn_id = f"t{self._turn}"
        keys = tuple(item.key for item in inputs)
        self._queue.put_nowait(TurnStarted(turn_id, TurnOrigin.INPUT, keys, self._generation))
        for key in keys:
            self._queue.put_nowait(InputInContext(key, turn_id, self._generation))
        self._queue.put_nowait(completed(turn_id, "MEIVA_DISPLAY_TO_USER\nok"))

    async def reconcile(self, keys: Sequence[str]) -> Mapping[str, Reconciliation]:
        return dict.fromkeys(keys, Reconciliation.NOT_FOUND)

    def adopt(self, keys: Sequence[str]) -> None:
        del keys

    async def events(self) -> AsyncIterator[BridgeEvent]:
        while (event := await self._queue.get()) is not None:
            yield event

    async def interrupt(self, *, turn_id: str | None = None) -> object:
        del turn_id
        return object()

    async def close(self, *, reason: str = "closed") -> None:
        del reason
        self._queue.put_nowait(None)


def _seed_stub_record(
    unit_home: Path, workspace: Path, harness: Harness, session_id: str
) -> dict[str, str]:
    env = {
        "HOME": str(unit_home),
        "CODEX_HOME": str(unit_home / "codex"),
        "CLAUDE_CONFIG_DIR": str(unit_home / ".claude"),
    }
    if harness is Harness.ANTIGRAVITY:
        rec = (
            unit_home
            / ".gemini/antigravity-cli/brain"
            / session_id
            / ".system_generated/logs/transcript_full.jsonl"
        )
    elif harness is Harness.CODEX:
        rec = (
            unit_home
            / "codex/sessions/2026/12/03"
            / f"rollout-2026-12-03T08-00-00-{session_id}.jsonl"
        )
    else:
        slug = "".join(ch if ch.isalnum() else "-" for ch in str(workspace))
        rec = unit_home / ".claude/projects" / slug / f"{session_id}.jsonl"
    rec.parent.mkdir(parents=True, exist_ok=True)
    _ = rec.write_text("", encoding="utf-8")
    return env


@pytest.mark.parametrize("harness", [Harness.ANTIGRAVITY, Harness.CODEX, Harness.CLAUDE_CODE])
async def test_drive_external_sets_handoff_on_cold_session_and_refreshes_disk_when_warm(
    harness: Harness,
    unit_home: Path,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = _external_agent(db_conn, harness=harness.value)
    session = _StubSession("warm-session-1")
    roots = bridge_root_values()
    bridge = HarnessBridge(
        harness,
        agent_id,
        lambda _resume: session,
        timestamp_prefix=roots.timestamp_prefix,
        registration_ttl_seconds=30,
        clock=Clock.from_settings(),
        handle_rng=roots.handle_rng,
        controller_pid=roots.controller_pid,
    )
    workspace = paths.workspace_dir(agent_id, home=unit_home)
    env = _seed_stub_record(unit_home, workspace, harness, "warm-session-1")
    ongoing = "Check the persisted cold-start work."
    _ = (workspace / "ongoing.md").write_text(f"## Doing\n- {ongoing}", encoding="utf-8")

    def custom_section(_slices: AgentSlices, *, catalog: object) -> str:
        del catalog
        return "# Custom Plugin Section\n\nFollow the cluster workflow."

    registry = ExtensionRegistry(
        (("demo", PluginContributions(system_prompt_sections=(PromptSection(custom_section),))),)
    )
    base = harness_runtime(None, agent_id=agent_id)
    ctx = replace(
        base,
        meiva_home=unit_home,
        environ=env,
        harness=harness,
        harness_bridge=bridge,
        extensions=registry,
    )

    try:
        _ = insert_row(db_conn, agent_id, "chat", "user", "first cold message")
        async with asyncio.timeout(30):
            first = await _drive(ctx, agent_id, aops_pool, database_gate)
        assert first.completed_idle
        assert bridge.session_id == "warm-session-1"
        first_sent = session.delivered[0][0].text
        assert f"# Role & Operating Context — Agent #{agent_id}" in first_sent
        assert "meiva.self" in first_sent
        assert "# Custom Plugin Section" in first_sent
        assert ongoing in first_sent

        updated_ctx = replace(
            ctx,
            agent=fixture_slices({"fast_acknowledgement": True}, default_reader=defaults()),
        )
        _ = insert_row(db_conn, agent_id, "chat", "user", "second warm message")
        async with asyncio.timeout(30):
            second = await _drive(updated_ctx, agent_id, aops_pool, database_gate)
        assert second.completed_idle
        second_sent = session.delivered[1][0].text
        assert ongoing not in second_sent
        assert "# Role & Operating Context" not in second_sent
        on_disk = instructions_path(workspace).read_text(encoding="utf-8")
        assert ongoing not in on_disk
        assert "one brief visible confirmation" in on_disk
        assert "Skip low-information opening acknowledgements" not in on_disk
    finally:
        await bridge.close()


async def test_claude_reopens_projection_after_drain_timeout(
    unit_home: Path,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    harness = Harness.CLAUDE_CODE
    agent_id = _external_agent(db_conn, harness=harness.value)
    sid = "recover-after-drain"
    sessions: list[_StubSession] = []
    projected: list[TurnStarted] = []
    cancelled = asyncio.Event()

    def make_session(_handle: str) -> _StubSession:
        session = _StubSession(sid)
        sessions.append(session)
        return session

    async def observe(event: BridgeEvent, session_id: str | None) -> bool:
        assert session_id == sid
        if isinstance(event, TurnStarted):
            projected.append(event)
        if isinstance(event, TurnCompleted) and len(projected) == 1:
            try:
                _ = await asyncio.Event().wait()
            finally:
                cancelled.set()
        return False

    async def flush() -> bool:
        return True

    roots = bridge_root_values()
    bridge = HarnessBridge(
        harness,
        agent_id,
        make_session,
        timestamp_prefix=roots.timestamp_prefix,
        registration_ttl_seconds=30,
        clock=Clock.from_settings(),
        handle_rng=roots.handle_rng,
        controller_pid=roots.controller_pid,
    )
    workspace = paths.workspace_dir(agent_id, home=unit_home)
    ctx = replace(
        harness_runtime(None, agent_id=agent_id),
        meiva_home=unit_home,
        environ=_seed_stub_record(unit_home, workspace, harness, sid),
        harness=harness,
        harness_bridge=bridge,
        observe_external_timeline=observe,
        flush_external_timeline=flush,
    )
    try:
        _ = insert_row(db_conn, agent_id, "chat", "user", "before the timeout")
        async with asyncio.timeout(10):
            first = await _drive(ctx, agent_id, aops_pool, database_gate)
        assert first.completed_idle
        assert cancelled.is_set()
        (warning,) = loguru_records.extras(event="harness_live_timeline_failed")
        assert warning["reason"] == "timeout"
        assert warning["notification_in_flight"] is True

        _ = insert_row(db_conn, agent_id, "chat", "user", "after the timeout")
        async with asyncio.timeout(10):
            second = await _drive(ctx, agent_id, aops_pool, database_gate)
        assert second.completed_idle
        assert len(projected) == 2
        assert projected[0].keys != projected[1].keys
        assert len(sessions) == 2
        assert len(sessions[0].delivered) == len(sessions[1].delivered) == 1
        assert bridge.session_id == sid
    finally:
        await bridge.close()
