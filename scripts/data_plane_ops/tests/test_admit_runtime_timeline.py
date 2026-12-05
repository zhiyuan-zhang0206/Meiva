from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.checkpoint.base import ChannelVersions, empty_checkpoint
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import PreparedRecordActivation, admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from agent.runtime.external.harness_inbox import remember_record_inputs
from agent.runtime.native.seal import NATIVE_TIMELINE_TURN
from base.agents.context import MeivaContext
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.history.transcript_timeline.record.harness import entry_reader, record_file
from base.agents.runtime_events.model import EffectKind
from base.agents.runtime_events.reader import active_stream
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import format_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import clock_at
from base.clock.tests.seeded_rng import seeded_rng
from base.db import Database
from base.events.live.bus import EventBus
from base.host.boundary.json_values import is_object_dict
from base.lm.harness import AssistantText, TextBlockCompleted, TextDelta, TurnOrigin, TurnStarted
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.entries import AgentText
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.paths import harness_sessions_dir
from scripts.data_plane_ops.tests.runtime_timeline_activation_support import (
    BUDGET,
    admit_before_timeline_activation,
    external_turn_rows,
    insert_done_inbound,
    noop_reduce,
    provider_record_path,
    read_indexed_payloads,
    seed_legacy_agent,
    write_external_turn,
    write_jsonl,
)
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.scheduling.admission import (
    AdmissionAttempts,
    ReadAdmissionRecord,
)
from services.agent_runner.agent_host.scheduling.record_recovery.admitted_record import (
    prepare_admitted_record,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    SourceUnprovenError,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts
from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter
from services.agent_runner.agent_host.timeline.runtime_timeline_effects import (
    publication_settler,
    reconcile_effects,
)


async def _seal_record(recovery: RecordRecovery, owner: RuntimeIncarnation, machine: str) -> None:
    prepared = await recovery.prepare(owner, machine)
    source = next(src for src in prepared if src.watermark.source_kind == RECORD)
    assert await recovery.store.seal(owner, source, uuid4(), reduce=noop_reduce)


def _assert_new_publication(db_conn: psycopg.Connection, agent: int, new_offset: int) -> None:
    (offset,) = _publication_offsets(db_conn, agent)
    assert offset > new_offset


def _assert_activation_deferred(db_conn: psycopg.Connection, agent: int) -> None:
    assert active_stream(db_conn, agent) is None
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s", (agent,)
    ).fetchone() == (0,)
    assert db_conn.execute("SELECT status FROM agents_meta WHERE id=%s", (agent,)).fetchone() == (
        "running",
    )


def _assert_admission_watermark(db_conn: psycopg.Connection, agent: int, cutoff: int) -> None:
    assert active_stream(db_conn, agent) is not None
    saved = db_conn.execute(
        "SELECT m.last_admission_at, b.state, w.legacy_settled_cut,"
        " w.complete_position, w.handoff_end FROM agents_meta m"
        " JOIN runtime_record_bindings b ON b.agent_id=m.id"
        " JOIN runtime_source_watermarks w USING (binding_id)"
        " WHERE m.id=%s AND w.source_kind='record'",
        (agent,),
    ).fetchone()
    assert saved is not None and saved[1:] == ("active", cutoff, cutoff, cutoff)
    assert saved[0] is not None


@pytest.mark.parametrize(
    ("harness", "verify_growth", "late_reply", "input_mode"),
    [
        (harness, growth, late, mode)
        for harness in ("antigravity", "codex", "claude_code")
        for growth, late, mode in (
            (0, None, "normal"),
            (1, None, "normal"),
            (3, None, "normal"),
            (0, "after_verify", "normal"),
            (0, "before_input", "normal"),
            (0, None, "missing"),
            (0, None, "rewritten"),
            (0, None, "retry"),
            (0, "interleaved", "missing"),
        )
    ]
    + [
        ("claude_code", 0, None, f"collision-{order}-{route}")
        for order in ("old-first", "old-last", "duplicate")
        for route in ("direct", "pending")
    ]
    + [
        ("claude_code", 0, None, mode)
        for mode in (
            "newline",
            "nfc",
            "block-stop-direct",
            "terminal-fallback",
            "late-terminal-exact",
            "late-terminal-fallback",
        )
    ],
)
async def test_admit_external_cuts_history_even_when_old_reply_clock_is_ahead(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    loguru_records: LogRecords,
    tmp_path: Path,
    harness: Harness,
    verify_growth: int,
    late_reply: str | None,
    input_mode: str,
) -> None:
    machine = "legacy-admission"
    home = tmp_path / "home"
    cwd = home / "workspaces" / "agent"
    cwd.mkdir(parents=True)
    agent = seed_legacy_agent(db_conn, harness=harness, machine=machine)
    session = str(uuid4())
    path = provider_record_path(tmp_path, harness, session, cwd)
    registry = FileSessionRegistry(harness_sessions_dir(home=home))
    instant = datetime(2026, 12, 4, 12, tzinfo=UTC)
    stamp = instant + timedelta(milliseconds=500)
    registry.save(
        SessionRecord(
            agent_id=agent,
            session_id=session,
            cwd=str(cwd),
            model="test",
            created_at=stamp.isoformat(),
            updated_at=stamp.isoformat(),
            harness=harness,
            generation=1,
        )
    )
    old_input = insert_done_inbound(db_conn, agent, "Old prompt")
    write_external_turn(
        path,
        harness=harness,
        session_id=session,
        cwd=cwd,
        turn_tag="old",
        input_key=old_input,
        prompt="Old prompt",
        reply="Old reply",
        stamp=stamp,
    )
    cutoff = path.stat().st_size
    _ = insert(db_conn, agent)
    attempts = 0

    def append_old_reply() -> None:
        write_external_turn(
            path,
            harness=harness,
            session_id=session,
            cwd=cwd,
            turn_tag=f"late-old-{path.stat().st_size}",
            input_key=old_input,
            prompt="Old prompt",
            reply="Late old reply",
            append=True,
            stamp=stamp,
        )

    def prepare(agent_id: int, target_machine: str) -> ReadAdmissionRecord:
        sample = prepare_admitted_record(
            agent_id,
            target_machine,
            pool=aops_pool,
            registry=registry,
            home=home,
            environ={"HOME": str(tmp_path)},
            budget=BUDGET,
            new_id=uuid4,
        )

        async def before_commit() -> PreparedRecordActivation | None:
            prepared = await sample()
            if prepared is None:
                return None

            def add_late_reply() -> None:
                nonlocal attempts, cutoff
                attempts += 1
                if attempts <= verify_growth:
                    append_old_reply()
                    cutoff = path.stat().st_size
                prepared.verify()
                if late_reply == "after_verify":
                    append_old_reply()

            return replace(prepared, verify=add_late_reply)

        return before_commit

    owner = await AdmissionAttempts(
        seeded_rng(),
        aops_pool,
        home=home,
        prepare_admitted_record=prepare,
    ).claim(agent, machine, uuid4(), db=database, resident=None)
    assert attempts == min(verify_growth + 1, 3)
    assert owner is not None
    if verify_growth == 3:
        _assert_activation_deferred(db_conn, agent)
        return
    _assert_admission_watermark(db_conn, agent, cutoff)
    observations = ObservationLedger(128)
    recovery = RecordRecovery(
        RecordStore(
            aops_pool,
            produce_timeline=RecordTimeline(UserDeliveryMode.NAIVE, UnreadRows(), observations),
            observations=observations,
        ),
        budget=BUDGET,
        scan_limit=10,
        check_interval_s=0.0,
    )
    if late_reply == "before_input":
        append_old_reply()
        await _seal_record(recovery, owner, machine)
        assert db_conn.execute(
            "SELECT count(*) FROM agent_runtime_effects WHERE agent_id=%s AND kind='publication'",
            (agent,),
        ).fetchone() == (0,)

    if input_mode != "normal":
        await _assert_observed_reply(
            db_conn,
            aops_pool,
            owner,
            recovery,
            observations,
            machine,
            path,
            session,
            cwd,
            harness,
            instant,
            input_mode,
            append_old_reply if late_reply == "interleaved" else None,
        )
        await _assert_reconciled_reply(db_conn, aops_pool, database, event_bus, agent, instant)
        _assert_attribution_warning(loguru_records, agent, input_mode)
        return
    await _assert_matching_input_reply(
        db_conn,
        aops_pool,
        owner,
        recovery,
        machine,
        path,
        session,
        cwd,
        harness,
        stamp,
        late_reply=late_reply is not None,
    )


def _assert_attribution_warning(records: LogRecords, agent: int, input_mode: str) -> None:
    if input_mode in {"terminal-fallback", "late-terminal-fallback"}:
        (warning,) = records.extras(event="runtime_publication_digest_mismatch", level="WARNING")
        assert warning["agent_id"] == agent and warning["count"] == 1
    warnings = records.extras(event="runtime_publication_unattributed", level="WARNING")
    if input_mode in {"newline", "nfc", "block-stop-direct", "terminal-fallback"}:
        assert not warnings
    elif input_mode.startswith("late-terminal-") or (
        input_mode.startswith("collision-") and "duplicate" not in input_mode
    ):
        _assert_unattributed_warning(warnings, agent)


def _assert_unattributed_warning(warnings: list[dict[str, object]], agent: int) -> None:
    (warning,) = warnings
    assert warning["agent_id"] == agent
    assert warning["reason"] == "missing_evidence"
    assert warning["count"] == 1
    assert int(str(warning["end_pos"])) > int(str(warning["start_pos"]))


async def _assert_reconciled_reply(
    db_conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    agent: int,
    instant: datetime,
) -> None:
    with database.pool() as publish_pool:
        settle = publication_settler(publish_pool, clock_at(instant), event_bus)
        assert await reconcile_effects(pool, agent, EffectKind.PUBLICATION, settle) == 1
        assert await reconcile_effects(pool, agent, EffectKind.PUBLICATION, settle) == 0
    assert db_conn.execute(
        "SELECT count(*) FROM agent_publications WHERE agent_id=%s AND runtime_source_key IS NOT NULL",
        (agent,),
    ).fetchone() == (1,)


async def _assert_matching_input_reply(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    owner: RuntimeIncarnation,
    recovery: RecordRecovery,
    machine: str,
    path: Path,
    session: str,
    cwd: Path,
    harness: Harness,
    stamp: datetime,
    *,
    late_reply: bool,
) -> None:
    agent = owner.agent_id
    new_input = insert_done_inbound(db_conn, agent, "New prompt")
    await remember_record_inputs(
        MeivaContext(ops_pool=aops_pool, original_incarnation=owner),
        agent,
        [new_input],
    )
    new_offset = path.stat().st_size
    write_external_turn(
        path,
        harness=harness,
        session_id=session,
        cwd=cwd,
        turn_tag="new",
        input_key=new_input,
        prompt="New prompt",
        reply="New reply",
        append=True,
        stamp=stamp + timedelta(seconds=1),
    )
    await _seal_record(recovery, owner, machine)
    replies = [
        text
        for text in read_indexed_payloads(db_conn, agent, harness=harness, record_path=path)
        if text.endswith("reply")
    ]
    assert replies == (["New reply"] if not late_reply else ["Late old reply", "New reply"])
    _assert_new_publication(db_conn, agent, new_offset)


async def _assert_observed_reply(
    db_conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    owner: RuntimeIncarnation,
    recovery: RecordRecovery,
    observations: ObservationLedger,
    machine: str,
    path: Path,
    session: str,
    cwd: Path,
    harness: Harness,
    instant: datetime,
    input_mode: str,
    append_old_reply: Callable[[], None] | None,
) -> None:
    agent = owner.agent_id
    observer = ExternalDrafts(
        pool,
        owner,
        UserDeliveryMode.NAIVE,
        lambda _: None,
        None,
        clock=clock_at(instant),
        observations=observations,
    )
    ctx = MeivaContext(ops_pool=pool, original_incarnation=owner)
    if input_mode == "retry":
        failed_key = insert_done_inbound(db_conn, agent, "Failed launch input")
        await remember_record_inputs(ctx, agent, [failed_key])
        await observer.finish(force=True)
    new_key = insert_done_inbound(db_conn, agent, "New prompt")
    await remember_record_inputs(ctx, agent, [new_key])
    await observer.observe(
        TurnStarted(
            "host-new",
            TurnOrigin.INPUT,
            (new_key,),
            1,
            provider_turn_id="new" if harness == "codex" else None,
            record_start=path.stat().st_size,
        ),
        session,
    )
    if input_mode.startswith("late-terminal-"):
        await _assert_delayed_terminal_reply(
            db_conn,
            owner,
            recovery,
            observer,
            machine,
            path,
            session,
            cwd,
            instant,
            new_key,
            input_mode,
        )
        return
    if append_old_reply is not None:
        append_old_reply()
    reply = _write_unattributed_reply(path, session, cwd, harness, instant, new_key, input_mode)
    if append_old_reply is not None:
        append_old_reply()
    event = AssistantText("host-new", _observed_text(input_mode), block=reply.block)
    await _attribute_reply(
        db_conn,
        recovery,
        owner,
        machine,
        observer,
        event,
        session,
        input_mode,
    )
    await observer.observe(event, session)
    await observer.finish(force=True)
    assert _publication_offsets(db_conn, agent) == [reply.order.seq]
    _assert_pending_attribution(
        db_conn, agent, input_mode, interleaved=append_old_reply is not None
    )


def _publication_offsets(db_conn: psycopg.Connection, agent: int) -> list[int]:
    rows = db_conn.execute(
        "SELECT e.start_pos FROM agent_runtime_effects f JOIN agent_runtime_events e"
        " USING (agent_id,source_key) WHERE f.agent_id=%s AND f.kind='publication'",
        (agent,),
    ).fetchall()
    return [row[0] for row in rows]


async def _assert_delayed_terminal_reply(
    db_conn: psycopg.Connection,
    owner: RuntimeIncarnation,
    recovery: RecordRecovery,
    observer: ExternalDrafts,
    machine: str,
    path: Path,
    session: str,
    cwd: Path,
    instant: datetime,
    new_key: str,
    input_mode: str,
) -> None:
    rows = external_turn_rows(
        "claude_code",
        session_id=session,
        cwd=cwd,
        turn_tag="new",
        input_key=new_key,
        prompt="New prompt",
        reply="New reply",
        stamp=instant,
    )
    _add_colliding_reply(rows, "old-first")
    old_start = path.stat().st_size
    write_jsonl(path, rows[1:2], append=True)
    (old_reply,) = _read_replies(path, "claude_code", old_start)
    text = "New reply" if input_mode == "late-terminal-exact" else "Final provider frame differs"
    await observer.observe(AssistantText("host-new", text, block=old_reply.block), session)
    await _seal_record(recovery, owner, machine)
    await observer.finish(force=True)
    assert _publication_offsets(db_conn, owner.agent_id) == []

    write_jsonl(path, rows[:1], append=True)
    await _seal_record(recovery, owner, machine)
    assert _publication_offsets(db_conn, owner.agent_id) == []
    new_start = path.stat().st_size
    write_jsonl(path, rows[2:], append=True)
    await _seal_record(recovery, owner, machine)
    assert _publication_offsets(db_conn, owner.agent_id) == [new_start]


def _assert_pending_attribution(
    db_conn: psycopg.Connection, agent: int, input_mode: str, *, interleaved: bool
) -> None:
    if input_mode.startswith("collision-"):
        counts = db_conn.execute(
            "SELECT count(*) FILTER (WHERE f.fact_key LIKE 'timeline-reply-observation:%%'),"
            " count(*) FILTER (WHERE f.fact_key LIKE 'timeline-publication-duplicate:%%'),"
            " count(*) FILTER (WHERE f.fact_key LIKE 'timeline-publication-unattributed:%%')"
            " FROM runtime_source_facts f JOIN runtime_record_bindings b USING(binding_id)"
            " WHERE b.agent_id=%s",
            (agent,),
        ).fetchone()
        identical = int("duplicate" in input_mode)
        assert counts == (1, identical, 1 - identical)
        assert db_conn.execute(
            "SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s AND kind='reply'",
            (agent,),
        ).fetchone() == (2,)
    if interleaved:
        assert db_conn.execute(
            "SELECT count(*) FROM runtime_source_facts f JOIN runtime_record_bindings b"
            " USING(binding_id) WHERE b.agent_id=%s"
            " AND f.fact_key LIKE 'timeline-publication-unattributed:%%'",
            (agent,),
        ).fetchone() == (2,)


async def _attribute_reply(
    db_conn: psycopg.Connection,
    recovery: RecordRecovery,
    owner: RuntimeIncarnation,
    machine: str,
    observer: ExternalDrafts,
    event: AssistantText,
    session: str,
    input_mode: str,
) -> None:
    if input_mode.endswith("-direct") or input_mode == "terminal-fallback":
        await _complete_streamed_reply(observer, event, session, input_mode)
    await _seal_record(recovery, owner, machine)
    count = db_conn.execute(
        "SELECT count(*) FROM agent_runtime_effects WHERE agent_id=%s AND kind='publication'",
        (owner.agent_id,),
    ).fetchone()
    assert count == (int(input_mode.endswith("-direct")),)
    await observer.observe(event, session)
    if input_mode == "terminal-fallback":
        assert db_conn.execute(
            "SELECT count(*) FROM agent_runtime_effects WHERE agent_id=%s AND kind='publication'",
            (owner.agent_id,),
        ).fetchone() == (0,)


async def _complete_streamed_reply(
    observer: ExternalDrafts, event: AssistantText, session: str, mode: str
) -> None:
    assert event.block is not None
    await observer.observe(TextDelta(event.turn_id, "New ", block=event.block), session)
    partial = "reply draft" if mode == "block-stop-direct" else "reply"
    await observer.observe(TextDelta(event.turn_id, partial, block=event.block), session)
    await observer.observe(event, session)
    await observer.observe(TextBlockCompleted(event.turn_id, event.block, "reply"), session)


def _observed_text(input_mode: str) -> str:
    return {
        "newline": "New reply\r\n",
        "nfc": "New reply caf\u00e9",
        "terminal-fallback": "Final provider frame differs",
    }.get(input_mode, "New reply")


def _write_unattributed_reply(
    path: Path,
    session: str,
    cwd: Path,
    harness: Harness,
    instant: datetime,
    new_key: str,
    input_mode: str,
) -> AgentText:
    start = path.stat().st_size
    wire_key = str(uuid4()) if input_mode in {"rewritten", "retry"} else new_key
    record_text = "New reply cafe\u0301" if input_mode == "nfc" else "New reply"
    if input_mode not in {"rewritten", "retry"}:
        rows = external_turn_rows(
            harness,
            session_id=session,
            cwd=cwd,
            turn_tag="new",
            input_key=wire_key,
            prompt="New prompt",
            reply=record_text,
            stamp=instant,
        )
        if input_mode.startswith("collision-"):
            _add_colliding_reply(rows, input_mode)
        write_jsonl(path, rows if input_mode == "terminal-fallback" else rows[1:], append=True)
    else:
        write_external_turn(
            path,
            harness=harness,
            session_id=session,
            cwd=cwd,
            turn_tag="new",
            input_key=wire_key,
            prompt="New prompt",
            reply=record_text,
            append=True,
            stamp=instant,
        )
    replies = _read_replies(path, harness, start)
    if input_mode.startswith("collision-"):
        assert len(replies) == 2
        assert replies[0].key != replies[1].key and replies[0].block == replies[1].block
    reply = next(entry for entry in replies if entry.text == record_text)
    assert reply.block is not None
    return reply


def _read_replies(path: Path, harness: str, start: int) -> list[AgentText]:
    rows = record_file(harness, path).rows_forward(start).rows
    return [
        entry
        for entry in entry_reader(harness, UnreadRows()).entries(rows)
        if isinstance(entry, AgentText)
    ]


def _add_colliding_reply(rows: list[dict[str, object]], input_mode: str) -> None:
    row = rows[1]
    message = row["message"]
    assert is_object_dict(message)
    text = "New reply" if "duplicate" in input_mode else "Earlier colliding reply"
    collision: dict[str, object] = {
        **row,
        "uuid": str(uuid4()),
        "message": {
            **message,
            "content": [{"type": "text", "text": text}],
        },
    }
    rows.insert(1 if "old-first" in input_mode else 2, collision)


@pytest.mark.parametrize("expects_existing", [True, False])
async def test_admit_external_handles_missing_registry_atomically(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    expects_existing: bool,
) -> None:
    machine = "external-no-registry"
    agent = seed_legacy_agent(db_conn, harness="codex", machine=machine)
    if expects_existing:
        with db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE agent_harness_epochs SET session_id=%s WHERE agent_id=%s",
                (str(uuid4()), agent),
            )
    _ = insert(db_conn, agent)
    admission = AdmissionAttempts(
        seeded_rng(),
        aops_pool,
        home=tmp_path,
        prepare_admitted_record=partial(
            prepare_admitted_record,
            pool=aops_pool,
            registry=FileSessionRegistry(harness_sessions_dir(home=tmp_path)),
            home=tmp_path,
            environ={"HOME": str(tmp_path)},
            budget=BUDGET,
            new_id=uuid4,
        ),
    )
    host = uuid4()
    if expects_existing:
        with pytest.raises(SourceUnprovenError, match="has no registry"):
            _ = await admission.claim(agent, machine, host, db=database, resident=None)
        assert active_stream(db_conn, agent) is None
        assert db_conn.execute(
            "SELECT status, last_admission_at, write_lease_id FROM agents_meta WHERE id=%s",
            (agent,),
        ).fetchone() == ("idling", None, None)
        assert (
            db_conn.execute(
                "SELECT 1 FROM runtime_record_bindings WHERE agent_id=%s", (agent,)
            ).fetchone()
            is None
        )
        return

    owner = await admission.claim(agent, machine, host, db=database, resident=None)
    assert owner is not None
    assert active_stream(db_conn, agent) is not None
    assert db_conn.execute(
        "SELECT state, session_id FROM runtime_record_bindings WHERE agent_id=%s", (agent,)
    ).fetchall() == [("launch_pending", None)]


async def test_admit_native_uses_checkpoint_even_when_old_reply_clock_is_ahead(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    machine = "native-admission"
    agent = seed_legacy_agent(db_conn, harness="meiva", machine=machine)
    _ = insert(db_conn, agent)
    host = uuid4()
    old_owner = await admit_before_timeline_activation(
        db_conn, aops_pool, agent, machine, host, database
    )
    instant = datetime(2026, 12, 4, 12, tzinfo=UTC)
    writer = await build_checkpointer(
        aops_pool,
        checkpoint_interval=1,
        expected_owner=host,
        stage_timeline=NativeTimelineWriter(UserDeliveryMode.NAIVE, clock_at(instant).now),
    )

    stamp = instant + timedelta(milliseconds=500)
    old = AIMessage(
        id="old-reply",
        content="Old reply",
        additional_kwargs={"meiva_created_at": format_utc_ms(stamp)},
    )
    new = AIMessage(
        id="new-reply",
        content="New reply",
        additional_kwargs={"meiva_created_at": format_utc_ms(stamp)},
    )

    async def save(
        incarnation: RuntimeIncarnation, parent: str | None, step: int, messages: list[BaseMessage]
    ) -> str:
        config: dict[str, object] = {
            "thread_id": str(agent),
            "checkpoint_ns": "",
            NATIVE_TIMELINE_TURN: step,
        }
        if parent is not None:
            config["checkpoint_id"] = parent
        checkpoint = empty_checkpoint()
        versions: ChannelVersions = {"messages": str(step)}
        checkpoint["channel_values"]["messages"] = messages
        checkpoint["channel_versions"].update(versions)
        saved = await writer.aput(
            bind_checkpoint_incarnation({"configurable": config}, incarnation),
            checkpoint,
            {"source": "loop", "step": step},
            versions,
        )
        return str(saved.get("configurable", {})["checkpoint_id"])

    parent = await save(old_owner, None, 1, [old])
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agents_meta SET status='idling' WHERE id=%s", (agent,))
    _ = insert(db_conn, agent)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, host, db=database)
    assert owner is not None
    saved = db_conn.execute(
        "SELECT m.last_admission_at, s.native_history_checkpoint_id FROM agents_meta m"
        " JOIN agent_runtime_streams s ON s.agent_id=m.id WHERE m.id=%s AND s.active",
        (agent,),
    ).fetchone()
    assert saved is not None and saved[1] == parent and saved[0] is not None
    _ = await save(owner, parent, 2, [old, new])
    assert db_conn.execute(
        "SELECT business_key FROM agent_runtime_effects WHERE agent_id=%s AND kind='publication'",
        (agent,),
    ).fetchall() == [("assistant:new-reply:0.0",)]
