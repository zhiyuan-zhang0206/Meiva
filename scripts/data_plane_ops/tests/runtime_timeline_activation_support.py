from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from langchain_core.messages import HumanMessage
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.harness import record_file, wire_id
from base.agents.history.transcript_timeline.record.read import read_sealed_record_bodies
from base.agents.history.transcript_timeline.sent import load_sent_rows, sent_inputs
from base.agents.messages.harness_input_key import EXTERNAL_ACCEPTED_INPUTS, row_input_key
from base.agents.messages.kwargs import MeivaMsgType, NoteTag
from base.agents.runtime_events.reader import active_stream, page, record_bindings
from base.agents.runtime_events.timing import ObservationLedger
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import format_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.lm.harness import AssistantText
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ReadBudget,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    PreparedSource,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts

STAMP = datetime(2026, 12, 1, 10, 0, tzinfo=UTC).isoformat()
_STAMP_MS = 1796119200000
BUDGET = ReadBudget(max_bytes=128 * 1024, max_rows=256, max_prefix_bytes=128 * 1024)


def seed_legacy_agent(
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


async def admit_before_timeline_activation(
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


def write_jsonl(path: Path, rows: list[dict[str, object]], *, append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "ab" if append else "wb"
    with path.open(mode) as handle:
        for row in rows:
            _ = handle.write((json.dumps(row) + "\n").encode())


def insert_done_inbound(
    db_conn: psycopg.Connection, agent_id: int, content: str, *, accepted_epoch: int | None = None
) -> str:
    with db_conn.transaction():
        row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, source, status, created_at, claimed_at) "
            "VALUES (%s, %s, 'user', 'done', %s, %s) RETURNING id",
            (agent_id, content, STAMP, STAMP),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    key = row_input_key(row[0], None)
    if accepted_epoch is not None:
        _ = db_conn.execute(
            "UPDATE inbound_messages SET payload=jsonb_build_object(%s::text,"
            " jsonb_build_object(%s::text, %s::int)) WHERE id=%s",
            (EXTERNAL_ACCEPTED_INPUTS, key, accepted_epoch, row[0]),
        )
        db_conn.commit()
    return key


def provider_record_path(tmp_path: Path, harness: str, session_id: str, cwd: Path) -> Path:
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


def external_turn_rows(
    harness: str,
    *,
    session_id: str,
    cwd: Path,
    turn_tag: str,
    input_key: str,
    prompt: str,
    reply: str,
    include_header: bool = False,
    stamp: datetime | None = None,
) -> list[dict[str, object]]:
    iso_stamp = STAMP if stamp is None else format_utc_ms(stamp)
    stamp_ms = _STAMP_MS if stamp is None else int(stamp.timestamp() * 1000)
    match harness:
        case "codex":
            rows: list[dict[str, object]] = []
            if include_header:
                rows.append({"type": "session_meta", "payload": {"history_mode": "paginated"}})
            rows.extend(
                [
                    {
                        "timestamp": iso_stamp,
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": turn_tag,
                            "started_at_ms": stamp_ms,
                            "completed_at_ms": stamp_ms,
                            "item": {
                                "type": "UserMessage",
                                "id": f"u-{turn_tag}",
                                "client_id": input_key,
                                "content": [{"type": "text", "text": prompt}],
                            },
                        },
                    },
                    {
                        "timestamp": iso_stamp,
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": turn_tag,
                            "started_at_ms": stamp_ms,
                            "completed_at_ms": stamp_ms,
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
                    "timestamp": iso_stamp,
                    "isSidechain": False,
                    "sessionId": session_id,
                    "cwd": str(cwd),
                    "message": {"role": "user", "content": prompt},
                },
                {
                    "type": "assistant",
                    "uuid": f"asst-{turn_tag}",
                    "timestamp": iso_stamp,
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
                {
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": iso_stamp,
                    "content": prompt,
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": iso_stamp,
                    "content": reply,
                },
            ]
        case _:
            raise ValueError(f"unsupported harness {harness}")


async def noop_reduce(
    _conn: AsyncConnection, _source: PreparedSource, _facts: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    return ()


async def seal_record(recovery: RecordRecovery, owner: RuntimeIncarnation, machine: str) -> None:
    prepared = await recovery.prepare(owner, machine)
    source = next(src for src in prepared if src.watermark.source_kind == RECORD)
    assert await recovery.store.seal(owner, source, uuid4(), reduce=noop_reduce)


async def assert_reply_survives_observer_restart(
    db_conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    owner: RuntimeIncarnation,
    machine: str,
    observer: ExternalDrafts,
    reply: AssistantText,
    session: str,
) -> None:
    agent = owner.agent_id
    await observer.observe(replace(reply, record_only=True), session)
    await observer.observe(replace(reply, generation=reply.generation + 1), session)
    await observer.observe(reply, str(uuid4()))
    assert _observed_reply_count(db_conn, agent) == 0
    await observer.observe(reply, session)
    await observer.observe(reply, session)
    assert _observed_reply_count(db_conn, agent) == 1
    assert not publication_offsets(db_conn, agent)

    recovered = ObservationLedger(128)
    recovery = RecordRecovery(
        RecordStore(
            pool,
            produce_timeline=RecordTimeline(UserDeliveryMode.NAIVE, UnreadRows(), recovered),
            observations=recovered,
        ),
        budget=BUDGET,
        scan_limit=10,
        check_interval_s=0,
    )
    await seal_record(recovery, owner, machine)
    assert len(publication_offsets(db_conn, agent)) == 1


def _observed_reply_count(conn: psycopg.Connection, agent: int) -> int:
    count = conn.execute(
        "SELECT count(*) FROM runtime_source_facts JOIN runtime_record_bindings USING(binding_id)"
        " WHERE agent_id=%s AND fact_key LIKE 'timeline-reply-observation:%%'",
        (agent,),
    ).fetchone()
    assert count is not None
    return int(count[0])


def system_note(msg_id: str, text: str, tag: NoteTag) -> HumanMessage:
    return HumanMessage(
        id=msg_id,
        content=text,
        additional_kwargs={
            "meiva_msg_type": MeivaMsgType.SYSTEM_NOTE.value,
            "meiva_note_tag": tag.value,
        },
    )


def user_inbound(msg_id: str, text: str) -> HumanMessage:
    return HumanMessage(
        id=msg_id,
        content=text,
        additional_kwargs={
            "meiva_msg_type": MeivaMsgType.INBOUND.value,
            "meiva_source": "user",
        },
    )


def write_external_turn(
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
    stamp: datetime | None = None,
    explicit_legacy_marker: bool = True,
) -> None:
    offset = record_path.stat().st_size if append and record_path.exists() else 0
    rows = external_turn_rows(
        harness,
        session_id=session_id,
        cwd=cwd,
        turn_tag=turn_tag,
        input_key=input_key,
        prompt=prompt,
        reply=reply,
        include_header=not append,
        stamp=stamp,
    )
    if harness == "antigravity" and explicit_legacy_marker:
        rows[0]["content"] = (
            f"<USER_REQUEST>\n<!-- meiva-input:{text_sha256(input_key)} -->\n{prompt}\n</USER_REQUEST>"
        )
    if harness == "antigravity" and not explicit_legacy_marker:
        ledger = inputs_path(record_path)
        record_sent_input(
            ledger,
            key=input_key,
            min_offset=offset,
            text_sha256=text_sha256(prompt),
            image_count=0,
        )
        write_jsonl(record_path, rows, append=append)
        record_bound_inputs(ledger, {offset: input_key})
        return
    write_jsonl(record_path, rows, append=append)


def publication_offsets(db_conn: psycopg.Connection, agent: int) -> list[int]:
    rows = db_conn.execute(
        "SELECT e.start_pos FROM agent_runtime_effects f JOIN agent_runtime_events e"
        " USING (agent_id,source_key) WHERE f.agent_id=%s AND f.kind='publication'",
        (agent,),
    ).fetchall()
    return [row[0] for row in rows]


def read_indexed_payloads(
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
