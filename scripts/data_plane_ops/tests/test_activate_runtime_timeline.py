from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.base import ChannelVersions, CheckpointMetadata, empty_checkpoint
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from agent.runtime.native.seal import NATIVE_TIMELINE_TURN
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.harness import record_file, wire_id
from base.agents.history.transcript_timeline.record.read import read_sealed_record_bodies
from base.agents.history.transcript_timeline.sent import load_sent_rows, sent_inputs
from base.agents.messages.harness_input_key import row_input_key
from base.agents.messages.kwargs import MeivaMsgType, NoteTag
from base.agents.runtime_events.reader import active_stream, page, record_bindings
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database, create_agent
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.paths import harness_sessions_dir
from scripts.data_plane_ops.activate_runtime_timeline import (
    ActivationStatus,
    activate_agent,
    activate_batch,
    main,
)
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
    pin_cut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    PreparedSource,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter

_STAMP = datetime(2026, 12, 1, 10, 0, tzinfo=UTC).isoformat()
_STAMP_MS = 1796119200000
_BUDGET = ReadBudget(max_bytes=128 * 1024, max_rows=256, max_prefix_bytes=128 * 1024)


def _seed_legacy_agent(
    db_conn: psycopg.Connection,
    *,
    harness: str,
    machine: str,
    status: str = "idling",
    display_to_user: bool = True,
    delivery_mode: str = "naive",
) -> int:
    agent = create_agent(db_conn)
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta (id, status, machine, harness, display_to_user, birth_config) "
            "VALUES (%s, %s, %s, %s, %s, jsonb_build_object('user_delivery_mode', %s::text))",
            (agent, status, machine, harness, display_to_user, delivery_mode),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id, seq, harness, switched_by) "
            "VALUES (%s, 0, %s, 'birth')",
            (agent, harness),
        )
    return agent


async def _admit_before_timeline_activation(
    conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    agent: int,
    machine: str,
    host: UUID,
    database: Database,
) -> RuntimeIncarnation:
    owner = await admit_hosted_runtime(pool, agent, machine, host, db=database)
    assert owner is not None
    with conn.transaction():
        _ = conn.execute("DELETE FROM agent_runtime_streams WHERE agent_id=%s", (agent,))
    return owner


def _write_jsonl(path: Path, rows: list[dict[str, object]], *, append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "ab" if append else "wb"
    with path.open(mode) as handle:
        for row in rows:
            _ = handle.write((json.dumps(row) + "\n").encode())


def _insert_done_inbound(db_conn: psycopg.Connection, agent_id: int, content: str) -> str:
    with db_conn.transaction():
        row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, source, status, created_at, claimed_at) "
            "VALUES (%s, %s, 'user', 'done', %s, %s) RETURNING id",
            (agent_id, content, _STAMP, _STAMP),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    return row_input_key(row[0], None)


def _provider_record_path(tmp_path: Path, harness: str, session_id: str, cwd: Path) -> Path:
    match harness:
        case "codex":
            return tmp_path / f".codex/sessions/2026/12/01/rollout-{session_id}.jsonl"
        case "claude_code":
            slug = re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
            return tmp_path / ".claude/projects" / slug / f"{session_id}.jsonl"
        case "antigravity":
            return (
                tmp_path
                / f".gemini/antigravity-cli/brain/{session_id}/.system_generated/logs/transcript_full.jsonl"
            )
        case _:
            raise ValueError(f"unsupported harness {harness}")


def _external_turn_rows(
    harness: str,
    *,
    session_id: str,
    cwd: Path,
    turn_tag: str,
    input_key: str,
    prompt: str,
    reply: str,
    include_header: bool = False,
) -> list[dict[str, object]]:
    match harness:
        case "codex":
            rows: list[dict[str, object]] = []
            if include_header:
                rows.append({"type": "session_meta", "payload": {"history_mode": "paginated"}})
            rows.extend(
                [
                    {
                        "timestamp": _STAMP,
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": turn_tag,
                            "started_at_ms": _STAMP_MS,
                            "completed_at_ms": _STAMP_MS,
                            "item": {
                                "type": "UserMessage",
                                "id": f"u-{turn_tag}",
                                "client_id": input_key,
                                "content": [{"type": "text", "text": prompt}],
                            },
                        },
                    },
                    {
                        "timestamp": _STAMP,
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": turn_tag,
                            "started_at_ms": _STAMP_MS,
                            "completed_at_ms": _STAMP_MS,
                            "item": {
                                "type": "AgentMessage",
                                "id": f"a-{turn_tag}",
                                "content": [{"type": "Text", "text": reply}],
                            },
                        },
                    },
                ]
            )
            return rows
        case "claude_code":
            return [
                {
                    "type": "user",
                    "uuid": wire_id(harness, input_key),
                    "promptId": turn_tag,
                    "timestamp": _STAMP,
                    "isSidechain": False,
                    "sessionId": session_id,
                    "cwd": str(cwd),
                    "message": {"role": "user", "content": prompt},
                },
                {
                    "type": "assistant",
                    "uuid": f"asst-{turn_tag}",
                    "timestamp": _STAMP,
                    "isSidechain": False,
                    "sessionId": session_id,
                    "cwd": str(cwd),
                    "apiBlockIndex": 0,
                    "message": {
                        "id": f"msg-{turn_tag}",
                        "role": "assistant",
                        "model": "claude-sonnet-5-5",
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": reply}],
                    },
                },
            ]
        case "antigravity":
            return [
                {"type": "USER_INPUT", "status": "DONE", "created_at": _STAMP, "content": prompt},
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": _STAMP,
                    "content": reply,
                },
            ]
        case _:
            raise ValueError(f"unsupported harness {harness}")


async def _noop_reduce(
    _conn: AsyncConnection, _source: PreparedSource, _facts: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    return ()


def _system_note(msg_id: str, text: str, tag: NoteTag) -> HumanMessage:
    return HumanMessage(
        id=msg_id,
        content=text,
        additional_kwargs={
            "meiva_msg_type": MeivaMsgType.SYSTEM_NOTE.value,
            "meiva_note_tag": tag.value,
        },
    )


def _user_inbound(msg_id: str, text: str) -> HumanMessage:
    return HumanMessage(
        id=msg_id,
        content=text,
        additional_kwargs={
            "meiva_msg_type": MeivaMsgType.INBOUND.value,
            "meiva_source": "user",
        },
    )


def _write_external_turn(
    record_path: Path,
    *,
    harness: str,
    session_id: str,
    cwd: Path,
    turn_tag: str,
    input_key: str,
    prompt: str,
    reply: str,
    append: bool = False,
) -> None:
    offset = record_path.stat().st_size if append and record_path.exists() else 0
    rows = _external_turn_rows(
        harness,
        session_id=session_id,
        cwd=cwd,
        turn_tag=turn_tag,
        input_key=input_key,
        prompt=prompt,
        reply=reply,
        include_header=not append,
    )
    if harness == "antigravity":
        ledger = inputs_path(record_path)
        record_sent_input(
            ledger,
            key=input_key,
            min_offset=offset,
            text_sha256=text_sha256(prompt),
            image_count=0,
        )
        _write_jsonl(record_path, rows, append=append)
        record_bound_inputs(ledger, {offset: input_key})
        return
    _write_jsonl(record_path, rows, append=append)


def _read_indexed_payloads(
    db_conn: psycopg.Connection,
    agent_id: int,
    *,
    harness: Harness,
    record_path: Path,
) -> list[str]:
    stream = active_stream(db_conn, agent_id)
    assert stream is not None
    rows = [
        row
        for row in page(db_conn, agent_id, stream, first=1, last=stream.last_seq)
        if row.binding_id is not None
    ]
    bindings = record_bindings(db_conn, rows)
    assert len(bindings) == 1
    binding = next(iter(bindings.values()))
    anchor_row = db_conn.execute(
        "SELECT start_anchor_digest FROM runtime_source_watermarks "
        "WHERE binding_id = %s AND source_kind = %s",
        (binding.binding_id, RECORD),
    ).fetchone()
    assert anchor_row is not None and isinstance(anchor_row[0], str)
    resolved = read_sealed_record_bodies(
        record_file(harness, record_path),
        binding.batch(rows),
        start_anchor=anchor_row[0],
        policy=ReplyPolicy(False, "naive"),
        render_tool=format_tool_use,
        load_sent=lambda until, wanted: sent_inputs(
            load_sent_rows(
                db_conn,
                agent_id,
                until=until,
                wanted=wanted,
                wire_id=lambda key: wire_id(harness, key),
            ).rows
        ),
        unread=UnreadRows(),
    )
    return [resolved[str(row.seq)].payload for row in rows if str(row.seq) in resolved]


async def test_activate_native_cross_compaction_idempotent_and_continues_writing(
    db_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    machine = "activate-native-test"
    agent = _seed_legacy_agent(db_conn, harness="meiva", machine=machine)
    _ = insert(db_conn, agent)
    host = uuid4()
    owner = await _admit_before_timeline_activation(
        db_conn, aops_pool, agent, machine, host, database
    )
    parent_cfg = {"thread_id": str(agent), "checkpoint_ns": ""}

    async def save_ckpt(
        step: int, msgs: list[BaseMessage], *, boundary: bool = False, stage: bool = False
    ) -> None:
        async def noop_publish(_agent_id: int, _head: int) -> None:
            return None

        writer = await build_checkpointer(
            aops_pool,
            checkpoint_interval=1,
            expected_owner=host,
            stage_timeline=NativeTimelineWriter(UserDeliveryMode.NAIVE, system_clock().now)
            if stage
            else None,
            publish_timeline=noop_publish,
        )
        checkpoint = empty_checkpoint()
        versions: ChannelVersions = {"messages": str(step)}
        checkpoint["channel_values"]["messages"] = list(msgs)
        checkpoint["channel_versions"].update(versions)
        raw_metadata: dict[str, object] = {"source": "loop", "step": step}
        if boundary:
            raw_metadata["compact_boundary"] = True
        saved = await writer.aput(
            bind_checkpoint_incarnation(
                {"configurable": {**parent_cfg, NATIVE_TIMELINE_TURN: step}}, owner
            ),
            checkpoint,
            cast(CheckpointMetadata, raw_metadata),
            versions,
        )
        parent_cfg["checkpoint_id"] = str(saved.get("configurable", {})["checkpoint_id"])

    retained = AIMessage(id="reply-retained", content="Retained across compact")
    await save_ckpt(
        1,
        [
            SystemMessage(id="sys-1", content="System v1"),
            _system_note("note-1", "Agent identity v1", NoteTag.AGENT_ID),
            _user_inbound("in-1", "Before compact question"),
            AIMessage(id="reply-1", content="Before compact reply"),
            retained,
        ],
        boundary=True,
    )
    compact_req = HumanMessage(
        id="cmp-1",
        content="Compacted summary text",
        additional_kwargs={
            "meiva_msg_type": MeivaMsgType.COMPACT_REQUEST.value,
            "meiva_compact_id": "cmp-run-1",
        },
    )
    post_compact_msgs: list[BaseMessage] = [
        SystemMessage(id="sys-2", content="System v2"),
        _system_note("note-2", "Agent identity v2", NoteTag.AGENT_ID),
        compact_req,
        retained,
        _user_inbound("in-2", "After compact question"),
        AIMessage(id="reply-2", content="After compact reply"),
    ]
    await save_ckpt(2, post_compact_msgs)

    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agents_meta SET status = 'idling' WHERE id = %s", (agent,))

    dry = await activate_agent(
        db_url,
        agent,
        home=tmp_path / "home",
        environ={"HOME": str(tmp_path)},
        dry_run=True,
        new_id=uuid4,
    )
    assert dry.status is ActivationStatus.DRY_RUN_OK and dry.events_indexed > 0
    assert active_stream(db_conn, agent) is None
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_events WHERE agent_id = %s", (agent,)
    ).fetchone() == (0,)

    live = await activate_agent(
        db_url,
        agent,
        home=tmp_path / "home",
        environ={"HOME": str(tmp_path)},
        dry_run=False,
        new_id=uuid4,
    )
    assert live.status is ActivationStatus.ACTIVATED and live.events_indexed == dry.events_indexed
    stream = active_stream(db_conn, agent)
    assert stream is not None and stream.last_seq == live.last_seq

    walked = page(db_conn, agent, stream, first=1, last=stream.last_seq)
    assert [row.kind for row in walked] == [
        "input",
        "reply",
        "reply",
        "prompt",
        "standing_note",
        "compact",
        "input",
        "reply",
    ]
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_effects WHERE agent_id = %s AND kind = 'publication'",
        (agent,),
    ).fetchone() == (0,)

    again = await activate_agent(
        db_url,
        agent,
        home=tmp_path / "home",
        environ={"HOME": str(tmp_path)},
        dry_run=False,
        new_id=uuid4,
    )
    assert again.status is ActivationStatus.ALREADY_ACTIVE and again.last_seq == live.last_seq

    _ = insert(db_conn, agent)
    owner2 = await admit_hosted_runtime(aops_pool, agent, machine, host, db=database)
    assert owner2 is not None
    owner = owner2
    await save_ckpt(
        3,
        [
            *post_compact_msgs,
            _user_inbound("in-3", "Post activation question"),
            AIMessage(id="reply-3", content="Post activation reply"),
        ],
        stage=True,
    )
    after = active_stream(db_conn, agent)
    assert after is not None and after.last_seq > live.last_seq
    tail_rows = page(db_conn, agent, after, first=live.last_seq + 1, last=after.last_seq)
    assert [row.kind for row in tail_rows] == ["turn_opened", "input", "reply"]
    pubs = db_conn.execute(
        "SELECT business_key FROM agent_runtime_effects "
        "WHERE agent_id = %s AND kind = 'publication'",
        (agent,),
    ).fetchall()
    assert pubs == [("assistant:reply-3:0.0",)]


async def _assert_recovery_appends_new_turn(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    *,
    agent: int,
    machine: str,
    previous_seq: int,
) -> None:
    _ = insert(db_conn, agent)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, uuid4(), db=database)
    assert owner is not None
    recovery = RecordRecovery(
        RecordStore(
            aops_pool, produce_timeline=RecordTimeline(UserDeliveryMode.NAIVE, UnreadRows())
        ),
        budget=_BUDGET,
        scan_limit=10,
        check_interval_s=0.0,
    )
    prepared = await recovery.prepare(owner, machine)
    record_source = next(src for src in prepared if src.watermark.source_kind == RECORD)
    assert await recovery.store.seal(owner, record_source, uuid4(), reduce=_noop_reduce)

    after = active_stream(db_conn, agent)
    assert after is not None and after.last_seq > previous_seq
    new_rows = [
        row
        for row in page(db_conn, agent, after, first=previous_seq + 1, last=after.last_seq)
        if row.binding_id is not None
    ]
    assert [row.kind for row in new_rows] == ["input", "reply"]


@pytest.mark.parametrize("harness", ["antigravity", "codex", "claude_code"])
async def test_activate_external_harnesses_idempotent_and_continues_record_recovery(
    db_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    harness: Harness,
) -> None:
    machine = f"activate-{harness}"
    home = tmp_path / "home"
    cwd = home / "workspaces" / "agent"
    cwd.mkdir(parents=True)
    agent = _seed_legacy_agent(db_conn, harness=harness, machine=machine)
    session_id = str(uuid4())
    record_path = _provider_record_path(tmp_path, harness, session_id, cwd)

    key1 = _insert_done_inbound(db_conn, agent, "Legacy prompt 1")
    _write_external_turn(
        record_path,
        harness=harness,
        session_id=session_id,
        cwd=cwd,
        turn_tag="turn-1",
        input_key=key1,
        prompt="Legacy prompt 1",
        reply="Legacy reply 1",
    )

    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            session_id=session_id,
            cwd=str(cwd),
            model="test-model",
            created_at=_STAMP,
            updated_at=_STAMP,
            harness=harness,
            generation=1,
        )
    )
    environ = {"HOME": str(tmp_path)}

    dry = await activate_agent(
        db_url, agent, home=home, environ=environ, dry_run=True, new_id=uuid4
    )
    assert dry.status is ActivationStatus.DRY_RUN_OK and dry.verified_tail == dry.v1_tail == 2
    assert active_stream(db_conn, agent) is None
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id = %s", (agent,)
    ).fetchone() == (0,)

    live = await activate_agent(
        db_url, agent, home=home, environ=environ, dry_run=False, new_id=uuid4
    )
    assert live.status is ActivationStatus.ACTIVATED and live.verified_tail == live.v1_tail == 2
    stream = active_stream(db_conn, agent)
    assert stream is not None and stream.last_seq == live.last_seq
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_effects WHERE agent_id = %s AND kind = 'publication'",
        (agent,),
    ).fetchone() == (0,)

    again = await activate_agent(
        db_url, agent, home=home, environ=environ, dry_run=False, new_id=uuid4
    )
    assert again.status is ActivationStatus.ALREADY_ACTIVE and again.last_seq == live.last_seq
    assert _read_indexed_payloads(
        db_conn,
        agent,
        harness=harness,
        record_path=record_path,
    ) == ["Legacy prompt 1", "Legacy reply 1"]

    key2 = _insert_done_inbound(db_conn, agent, "New prompt 2")
    _write_external_turn(
        record_path,
        harness=harness,
        session_id=session_id,
        cwd=cwd,
        turn_tag="turn-2",
        input_key=key2,
        prompt="New prompt 2",
        reply="New reply 2",
        append=True,
    )
    await _assert_recovery_appends_new_turn(
        db_conn, aops_pool, database, agent=agent, machine=machine, previous_seq=live.last_seq
    )
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_effects WHERE agent_id = %s AND kind = 'publication'",
        (agent,),
    ).fetchone() == (1,)


async def test_activate_external_reuses_existing_active_binding_and_advances_unsealed_tail(
    db_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    machine = "activate-reuse-binding"
    home = tmp_path / "home"
    cwd = home / "workspaces" / "codex"
    cwd.mkdir(parents=True)
    agent = _seed_legacy_agent(db_conn, harness="codex", machine=machine)
    session_id = str(uuid4())
    record_path = _provider_record_path(tmp_path, "codex", session_id, cwd)

    key1 = _insert_done_inbound(db_conn, agent, "Sealed prompt 1")
    _write_jsonl(
        record_path,
        _external_turn_rows(
            "codex",
            session_id=session_id,
            cwd=cwd,
            turn_tag="turn-1",
            input_key=key1,
            prompt="Sealed prompt 1",
            reply="Sealed reply 1",
            include_header=True,
        ),
    )
    first_end = record_path.stat().st_size
    first_cut = pin_cut(record_path, first_end, _BUDGET)

    _ = insert(db_conn, agent)
    owner = await _admit_before_timeline_activation(
        db_conn, aops_pool, agent, machine, uuid4(), database
    )
    binding_id = uuid4()
    store = RecordStore(aops_pool)
    assert await store.register(
        owner,
        BindingSpec(binding_id, agent, 0, session_id, "codex", machine, 0, 1),
        sources=(
            SourceRegistration(
                RECORD,
                f"codex:{session_id}",
                record_path,
                session_id,
                ZERO_CUT,
                first_cut,
                first_cut,
            ),
        ),
        writer_closed=True,
    )
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agents_meta SET status = 'idling' WHERE id = %s", (agent,))

    key2 = _insert_done_inbound(db_conn, agent, "Unsealed tail prompt 2")
    _write_jsonl(
        record_path,
        _external_turn_rows(
            "codex",
            session_id=session_id,
            cwd=cwd,
            turn_tag="turn-2",
            input_key=key2,
            prompt="Unsealed tail prompt 2",
            reply="Unsealed tail reply 2",
        ),
        append=True,
    )
    final_end = record_path.stat().st_size

    outcome = await activate_agent(
        db_url,
        agent,
        home=home,
        environ={"HOME": str(tmp_path)},
        dry_run=False,
        new_id=uuid4,
    )
    assert outcome.status is ActivationStatus.ACTIVATED
    assert outcome.verified_tail == outcome.v1_tail == 4
    wm = db_conn.execute(
        "SELECT binding_id, complete_position, seal_id IS NOT NULL "
        "FROM runtime_source_watermarks WHERE binding_id = %s AND source_kind = 'record'",
        (binding_id,),
    ).fetchone()
    assert wm == (binding_id, final_end, True)


async def test_activate_batch_filters_skips_running_and_missing_files_and_cli(
    db_url: str,
    db_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    environ = {"HOME": str(tmp_path), "MEIVA_DB_URL": db_url}
    running_id = _seed_legacy_agent(
        db_conn, harness="meiva", machine="m-a", status="running", display_to_user=True
    )
    missing_registry_id = _seed_legacy_agent(
        db_conn, harness="antigravity", machine="m-a", status="idling", display_to_user=True
    )
    hidden_id = _seed_legacy_agent(
        db_conn, harness="meiva", machine="m-a", status="idling", display_to_user=False
    )
    missing_file_id = _seed_legacy_agent(
        db_conn, harness="codex", machine="m-b", status="idling", display_to_user=True
    )
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=missing_file_id,
            session_id=str(uuid4()),
            cwd=str(home / "workspaces" / str(missing_file_id)),
            model="gpt-5",
            created_at=_STAMP,
            updated_at=_STAMP,
            harness="codex",
            generation=1,
        )
    )

    outcomes = await activate_batch(
        db_url,
        visible_only=True,
        machine="m-a",
        home=home,
        environ=environ,
        dry_run=False,
        new_id=uuid4,
    )
    by_id = {item.agent_id: item.status for item in outcomes}
    assert by_id == {
        running_id: ActivationStatus.SKIPPED_RUNNING,
        missing_registry_id: ActivationStatus.SKIPPED_UNREADABLE,
    }
    assert active_stream(db_conn, running_id) is None
    assert active_stream(db_conn, hidden_id) is None
    missing_registry = next(item for item in outcomes if item.agent_id == missing_registry_id)
    assert missing_registry.detail == "session registry entry not found on this host"
    assert (
        db_conn.execute(
            "SELECT 1 FROM agent_runtime_streams WHERE agent_id=%s", (missing_registry_id,)
        ).fetchone()
        is None
    )
    assert (
        db_conn.execute(
            "SELECT 1 FROM runtime_record_bindings WHERE agent_id=%s", (missing_registry_id,)
        ).fetchone()
        is None
    )

    import asyncio

    rc = await asyncio.to_thread(
        main,
        ["--agent-id", str(missing_file_id), "--agent-id", str(missing_registry_id)],
        environ=environ,
        default_home=home,
        new_id=uuid4,
    )
    assert rc == 0
    assert active_stream(db_conn, missing_file_id) is None
