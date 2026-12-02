from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from base.agents.history.runtime_locators import RecordBodyBatch
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.read import read_sealed_record_bodies
from base.agents.history.transcript_timeline.sent import load_sent_rows, sent_inputs
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PENDING
from base.agents.runtime_events import reader as runtime_reader
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.db import Database, create_agent
from base.deploy.schema.forward_markers import RUNTIME_PUBLICATION_REFERENCE, RUNTIME_TIMELINE_INDEX
from base.events.live.bus import EventBus
from base.lm.harness import TurnCompleted, TurnOrigin, TurnStarted, Usage
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.registration import SecureRandom
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    HostRecordRecovery,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
    RECORD,
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts

_MACHINE = "mid-turn-recovery-test"


@dataclass(frozen=True)
class _ActiveSetup:
    agent_id: int
    session_id: str
    owner: RuntimeIncarnation
    binding: BindingSpec
    record_path: Path
    ledger_path: Path | None
    timers: ManualTimers
    host_recovery: HostRecordRecovery
    published_heads: list[tuple[int, int]]


class _GatedTimers:
    def __init__(self) -> None:
        self._now = 0.0
        self.sleeps: list[float] = []
        self._gate = asyncio.Event()
        self._waiting = asyncio.Event()

    def monotonic(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._now += seconds

    async def release_sleep(self) -> float:
        await self._waiting.wait()
        delay = self.sleeps[-1]
        self._now += delay
        self._waiting.clear()
        self._gate.set()
        await asyncio.sleep(0)
        return delay

    async def asleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._gate.clear()
        self._waiting.set()
        await self._gate.wait()


def _seed_v2_external_agent(
    db_conn: psycopg.Connection, *, harness: str, session_id: str
) -> tuple[int, UUID]:
    agent_id = create_agent(db_conn)
    context_id = uuid4()
    _ = db_conn.execute(
        "INSERT INTO schema_migrations (name) VALUES (%s), (%s) ON CONFLICT DO NOTHING",
        (RUNTIME_TIMELINE_INDEX, RUNTIME_PUBLICATION_REFERENCE),
    )
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id, status, machine, harness) "
        "VALUES (%s, 'idling', %s, %s) ON CONFLICT (id) DO UPDATE "
        "SET status='idling', machine=EXCLUDED.machine, harness=EXCLUDED.harness",
        (agent_id, _MACHINE, harness),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs "
        "(agent_id, seq, harness, session_id, source_start, switched_by) "
        "VALUES (%s, 0, %s, %s, 0, 'birth')",
        (agent_id, harness, session_id),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_streams (agent_id, epoch, context_id, active) "
        "VALUES (%s, 0, %s, TRUE)",
        (agent_id, context_id),
    )
    db_conn.commit()
    return agent_id, context_id


def _insert_claimed_chat(
    db_conn: psycopg.Connection, agent_id: int, content: str, input_key: str
) -> int:
    row = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, claimed_at, payload) "
        "VALUES (%s, %s, 'chat', 'user', 'claimed', now(), %s) RETURNING id",
        (agent_id, content, Jsonb({INPUT_KEY_FIELD: input_key})),
    ).fetchone()
    assert row is not None
    db_conn.commit()
    return cast(int, row[0])


def _append_jsonl(path: Path, *rows: dict[str, object]) -> int:
    offset = path.stat().st_size if path.exists() else 0
    with path.open("ab") as handle:
        for row in rows:
            _ = handle.write((json.dumps(row) + "\n").encode("utf-8"))
    return offset


def _events(
    db_conn: psycopg.Connection, agent_id: int
) -> list[tuple[int, str, UUID | None, bytes]]:
    rows = db_conn.execute(
        "SELECT seq, kind, turn_id, source_key FROM agent_runtime_events "
        "WHERE agent_id=%s ORDER BY seq",
        (agent_id,),
    ).fetchall()
    db_conn.commit()
    return [(cast(int, r[0]), cast(str, r[1]), cast(UUID | None, r[2]), bytes(r[3])) for r in rows]


async def _wait_until(predicate: Callable[[], bool], *, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("timed out waiting for mid-turn recovery condition")
        await asyncio.sleep(0.02)


def _turn_completed(turn_id: str, session_id: str, generation: int = 1) -> TurnCompleted:
    return TurnCompleted(
        turn_id=turn_id,
        text="",
        subtype="success",
        is_error=False,
        interrupted=False,
        stop_reason="end_turn",
        num_turns=1,
        duration_ms=10,
        usage=Usage(),
        cost_usd=None,
        cumulative_cost_usd=None,
        permission_denials=(),
        session_id=session_id,
        generation=generation,
    )


async def _setup_active_binding(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    *,
    harness: str,
    mark_warm_seal: bool = False,
) -> _ActiveSetup:
    session_id = str(uuid4())
    agent_id, _ = _seed_v2_external_agent(db_conn, harness=harness, session_id=session_id)
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status) "
        "VALUES (%s, 'wake', 'chat', 'user', 'pending')",
        (agent_id,),
    )
    db_conn.commit()
    owner = await admit_hosted_runtime(aops_pool, agent_id, _MACHINE, uuid4(), db=database)
    assert owner is not None
    _ = db_conn.execute("DELETE FROM inbound_messages WHERE agent_id=%s", (agent_id,))
    db_conn.commit()

    record_path = (
        tmp_path / "transcript_full.jsonl"
        if harness == "antigravity"
        else tmp_path / f"rollout-2026-12-03T00-00-00-{session_id}.jsonl"
    )
    _ = record_path.write_bytes(b"")
    ledger_path: Path | None = None
    sources: list[SourceRegistration] = [
        SourceRegistration(
            RECORD, f"{harness}:{session_id}", record_path, session_id, ZERO_CUT, ZERO_CUT, ZERO_CUT
        )
    ]
    if harness == "antigravity":
        ledger_path = inputs_path(record_path)
        _ = ledger_path.write_bytes(b"")
        sources.append(
            SourceRegistration(
                LEDGER,
                f"antigravity:{session_id}:ledger",
                ledger_path,
                session_id,
                ZERO_CUT,
                ZERO_CUT,
                ZERO_CUT,
            )
        )

    published_heads: list[tuple[int, int]] = []

    async def publish_head(aid: int, head: int) -> None:
        published_heads.append((aid, head))

    timers = ManualTimers()
    bus = EventBus.from_settings(rng=seeded_rng(), timers=timers)
    host_recovery = HostRecordRecovery(
        aops_pool,
        bus,
        FileSessionRegistry(tmp_path / "sessions"),
        home=tmp_path,
        environ={},
        machine=_MACHINE,
        rng=SecureRandom(seeded_rng()),
        runtime_owner=owner.owner,
        delivery_mode=UserDeliveryMode.SDK,
        publish_head=publish_head,
        timers=timers,
    )
    binding = BindingSpec(uuid4(), agent_id, 0, session_id, harness, _MACHINE, 0, 1)
    assert await host_recovery._recovery.scanner.store.register(
        owner, binding, sources=tuple(sources), writer_closed=True
    )
    if mark_warm_seal:
        with db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE runtime_source_watermarks SET seal_id=%s "
                "WHERE binding_id=%s AND source_kind='record'",
                (uuid4(), binding.binding_id),
            )
    return _ActiveSetup(
        agent_id=agent_id,
        session_id=session_id,
        owner=owner,
        binding=binding,
        record_path=record_path,
        ledger_path=ledger_path,
        timers=timers,
        host_recovery=host_recovery,
        published_heads=published_heads,
    )


def _assert_v2_input_item_has_inbound_id(
    db_conn: psycopg.Connection, setup: _ActiveSetup, chat_id: int
) -> None:
    stream = runtime_reader.active_stream(db_conn, setup.agent_id)
    assert stream is not None
    page_rows = runtime_reader.page(db_conn, setup.agent_id, stream, first=1, last=stream.last_seq)
    bindings_map = runtime_reader.record_bindings(db_conn, page_rows)
    input_row = next(r for r in page_rows if r.kind == "input")
    batch: RecordBodyBatch = bindings_map[setup.binding.binding_id].batch([input_row])
    bodies = read_sealed_record_bodies(
        AntigravityRecordFile(setup.record_path),
        batch,
        start_anchor=ZERO_CUT.anchor_digest,
        policy=ReplyPolicy(False, "sdk"),
        render_tool=format_tool_use,
        load_sent=lambda until, wanted: sent_inputs(
            load_sent_rows(
                db_conn,
                setup.agent_id,
                until=until,
                wanted=wanted,
                wire_id=lambda k: f"agy-input:{text_sha256(k)}",
            ).rows
        ),
        unread=UnreadRows(),
    )
    assert bodies[str(input_row.seq)].inbound_id == chat_id


def _append_antigravity_tool_and_checkpoint_steps(path: Path, now_iso: str) -> None:
    _ = _append_jsonl(
        path,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "thinking": "Inspecting timeline recovery code",
            "tool_calls": [{"name": "read_file", "args": {"Path": "workspace/a.py"}}],
            "created_at": now_iso,
        },
        {"type": "GENERIC", "status": "DONE", "content": "file contents A", "created_at": now_iso},
        {"type": "CHECKPOINT", "status": "DONE", "created_at": now_iso},
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "thinking": "After compaction, checking second file",
            "tool_calls": [{"name": "read_file", "args": {"Path": "workspace/b.py"}}],
            "created_at": now_iso,
        },
        {"type": "GENERIC", "status": "DONE", "content": "file contents B", "created_at": now_iso},
    )


def _assert_turn_events(
    db_conn: psycopg.Connection,
    agent_id: int,
    expected_kinds: list[str],
    turn_id: UUID,
) -> list[tuple[int, str, UUID | None, bytes]]:
    events = _events(db_conn, agent_id)
    assert [kind for _, kind, _, _ in events] == expected_kinds
    assert {tid for _, _, tid, _ in events} == {turn_id}
    assert len({key for _, _, _, key in events}) == len(events)
    return events


async def test_antigravity_mid_turn_sealing_with_checkpoint_pending_strip_and_final_turn_end(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    setup = await _setup_active_binding(
        db_conn, aops_pool, database, tmp_path, harness="antigravity", mark_warm_seal=True
    )
    assert setup.ledger_path is not None
    input_key, chat_text = "inbound-agy-mid-turn", "Check mid-turn sealing on 9333"
    chat_id = _insert_claimed_chat(db_conn, setup.agent_id, chat_text, input_key)
    assert [row.id for row in list_pending_inbounds(db_conn, setup.agent_id)] == [chat_id]

    drafts = ExternalDrafts(
        aops_pool,
        setup.owner,
        UserDeliveryMode.SDK,
        lambda _s: None,
        setup.host_recovery._recovery.scanner.store._publish_head,
    )
    await drafts.observe(
        TurnStarted("bridge-1", TurnOrigin.INPUT, (input_key,), 1), setup.session_id
    )
    turn_id = _events(db_conn, setup.agent_id)[0][2]
    assert turn_id is not None

    gated = _GatedTimers()
    mid_turn = setup.host_recovery.mid_turn(setup.owner, timers=gated)
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    async with mid_turn.active():
        record_sent_input(
            setup.ledger_path,
            key=input_key,
            min_offset=0,
            text_sha256=text_sha256(chat_text),
            image_count=0,
        )
        offset = _append_jsonl(
            setup.record_path,
            {"type": "USER_INPUT", "status": "DONE", "content": chat_text, "created_at": now_iso},
        )
        record_bound_inputs(setup.ledger_path, {offset: input_key})

        mid_turn.notify()
        assert await gated.release_sleep() == 0.25
        await _wait_until(
            lambda: any(k == "input" for _, k, _, _ in _events(db_conn, setup.agent_id))
        )

        ev1 = _assert_turn_events(db_conn, setup.agent_id, ["turn_opened", "input"], turn_id)
        assert setup.published_heads[-1] == (setup.agent_id, ev1[-1][0])
        assert list_pending_inbounds(db_conn, setup.agent_id) == []
        _assert_v2_input_item_has_inbound_id(db_conn, setup, chat_id)

        payload_row = db_conn.execute(
            "SELECT status, payload FROM inbound_messages WHERE id=%s", (chat_id,)
        ).fetchone()
        db_conn.commit()
        assert payload_row is not None and payload_row[0] == "claimed"
        assert isinstance(payload_row[1], dict)
        assert cast(dict[str, object], payload_row[1]).get(EXTERNAL_TIMELINE_PENDING) is False

        _append_antigravity_tool_and_checkpoint_steps(setup.record_path, now_iso)
        assert await gated.release_sleep() == 1.5
        await _wait_until(
            lambda: [k for _, k, _, _ in _events(db_conn, setup.agent_id)].count("tool_result") == 2
        )

        _ = _assert_turn_events(
            db_conn,
            setup.agent_id,
            [
                "turn_opened",
                "input",
                "reasoning",
                "tool_call",
                "tool_result",
                "system_return",
                "reasoning",
                "tool_call",
                "tool_result",
            ],
            turn_id,
        )

        _ = _append_jsonl(
            setup.record_path,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "All done with mid-turn recovery.",
                "created_at": now_iso,
            },
        )
        await drafts.observe(_turn_completed("bridge-1", setup.session_id), setup.session_id)

    await setup.host_recovery.recover(setup.owner)
    await drafts.finish()

    _ = _assert_turn_events(
        db_conn,
        setup.agent_id,
        [
            "turn_opened",
            "input",
            "reasoning",
            "tool_call",
            "tool_result",
            "system_return",
            "reasoning",
            "tool_call",
            "tool_result",
            "reply",
            "turn_ended",
        ],
        turn_id,
    )


async def test_mid_turn_concurrent_write_defers_quietly_without_warning_and_retries(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    setup = await _setup_active_binding(
        db_conn, aops_pool, database, tmp_path, harness="antigravity"
    )
    assert setup.ledger_path is not None
    input_key, chat_text = "inbound-agy-race", "Concurrent write test"
    _ = _insert_claimed_chat(db_conn, setup.agent_id, chat_text, input_key)

    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    _ = setup.record_path.write_bytes(b"{not-valid-json\n")
    record_bound_inputs(setup.ledger_path, {512: input_key})

    warnings: list[str] = []
    sink_id = logger.add(lambda msg: warnings.append(str(msg)), level="WARNING")
    try:
        pass1 = await setup.host_recovery._recover_mid_turn_once(setup.owner, check_launch=False)
        assert pass1.keep_watching and pass1.retry_needed
        assert _events(db_conn, setup.agent_id) == []

        _ = setup.record_path.write_bytes(b"")
        _ = setup.ledger_path.write_bytes(b"")
        record_sent_input(
            setup.ledger_path,
            key=input_key,
            min_offset=0,
            text_sha256=text_sha256(chat_text),
            image_count=0,
        )
        offset = _append_jsonl(
            setup.record_path,
            {"type": "USER_INPUT", "status": "DONE", "content": chat_text, "created_at": now_iso},
        )
        record_bound_inputs(setup.ledger_path, {offset: input_key})

        pass2 = await setup.host_recovery._recover_mid_turn_once(setup.owner, check_launch=False)
        assert pass2.keep_watching and not pass2.retry_needed and pass2.worked
        assert [k for _, k, _, _ in _events(db_conn, setup.agent_id)] == ["turn_opened", "input"]
    finally:
        logger.remove(sink_id)

    assert warnings == []


async def test_codex_mid_turn_sealing_keeps_turn_open_until_task_complete(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    setup = await _setup_active_binding(
        db_conn, aops_pool, database, tmp_path, harness="codex", mark_warm_seal=True
    )
    input_key = "inbound-codex-mid-turn"
    _ = _insert_claimed_chat(db_conn, setup.agent_id, "Run codex check", input_key)

    drafts = ExternalDrafts(
        aops_pool,
        setup.owner,
        UserDeliveryMode.SDK,
        lambda _s: None,
        setup.host_recovery._recovery.scanner.store._publish_head,
    )
    await drafts.observe(
        TurnStarted(
            "bridge-codex-1", TurnOrigin.INPUT, (input_key,), 1, provider_turn_id="codex-turn-1"
        ),
        setup.session_id,
    )
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    _ = _append_jsonl(
        setup.record_path,
        {
            "timestamp": now_iso,
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "codex-turn-1",
                "started_at_ms": 1764720001000,
                "completed_at_ms": 1764720001000,
                "item": {
                    "type": "UserMessage",
                    "id": "codex-user-1",
                    "client_id": input_key,
                    "content": [{"type": "text", "text": "Run codex check"}],
                },
            },
        },
        {
            "timestamp": now_iso,
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "codex-turn-1",
                "started_at_ms": 1764720002000,
                "completed_at_ms": 1764720003000,
                "item": {
                    "type": "Reasoning",
                    "id": "codex-reason-1",
                    "summary_text": ["Checking git status"],
                    "raw_content": [],
                },
            },
        },
    )

    mid = await setup.host_recovery._recover_mid_turn_once(setup.owner, check_launch=False)
    assert mid.keep_watching and mid.worked
    assert [k for _, k, _, _ in _events(db_conn, setup.agent_id)] == [
        "turn_opened",
        "input",
        "reasoning",
    ]
    assert list_pending_inbounds(db_conn, setup.agent_id) == []

    _ = _append_jsonl(
        setup.record_path,
        {
            "timestamp": now_iso,
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "codex-turn-1",
                "started_at_ms": 1764720004000,
                "completed_at_ms": 1764720004500,
                "item": {
                    "type": "AgentMessage",
                    "id": "codex-msg-1",
                    "content": [{"type": "Text", "text": "Codex reply"}],
                },
            },
        },
        {
            "timestamp": now_iso,
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "codex-turn-1"},
        },
    )
    await drafts.observe(_turn_completed("bridge-codex-1", setup.session_id), setup.session_id)
    await setup.host_recovery.recover(setup.owner)
    await drafts.finish()

    ev_end = _events(db_conn, setup.agent_id)
    assert [k for _, k, _, _ in ev_end] == [
        "turn_opened",
        "input",
        "reasoning",
        "reply",
        "turn_ended",
    ]
    assert len({tid for _, _, tid, _ in ev_end}) == 1
    assert len({key for _, _, _, key in ev_end}) == len(ev_end)


async def test_v1_agent_without_bindings_stops_mid_turn_loop_after_first_check(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    agent_id = create_agent(db_conn)
    _ = db_conn.execute(
        "INSERT INTO agents_meta (id, status, machine, harness) "
        "VALUES (%s, 'idling', %s, 'codex') ON CONFLICT (id) DO UPDATE "
        "SET status='idling', machine=EXCLUDED.machine, harness='codex'",
        (agent_id, _MACHINE),
    )
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status) "
        "VALUES (%s, 'wake', 'chat', 'user', 'pending')",
        (agent_id,),
    )
    db_conn.commit()
    owner = await admit_hosted_runtime(aops_pool, agent_id, _MACHINE, uuid4(), db=database)
    assert owner is not None

    timers = ManualTimers()
    bus = EventBus.from_settings(rng=seeded_rng(), timers=timers)
    host_recovery = HostRecordRecovery(
        aops_pool,
        bus,
        FileSessionRegistry(tmp_path / "sessions"),
        home=tmp_path,
        environ={},
        machine=_MACHINE,
        rng=SecureRandom(seeded_rng()),
        runtime_owner=owner.owner,
        timers=timers,
    )
    result = await host_recovery._recover_mid_turn_once(owner, check_launch=True)
    assert result.keep_watching is False
