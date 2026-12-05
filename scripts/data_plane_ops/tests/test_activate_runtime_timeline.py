from __future__ import annotations

from pathlib import Path
from typing import cast
from uuid import uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.base import ChannelVersions, CheckpointMetadata, empty_checkpoint
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from agent.runtime.native.seal import NATIVE_TIMELINE_TURN
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.messages.harness_input_key import EXTERNAL_ACCEPTED_INPUTS, INPUT_KEY_FIELD
from base.agents.messages.inbound import EXTERNAL_ATTEMPT_EPOCH, EXTERNAL_TIMELINE_PENDING
from base.agents.messages.kwargs import MeivaMsgType, NoteTag
from base.agents.runtime_events.reader import active_stream, page
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.paths import harness_sessions_dir
from scripts.data_plane_ops.activate_runtime_timeline import (
    ActivationStatus,
    activate_agent,
    activate_batch,
    main,
)
from scripts.data_plane_ops.tests.runtime_timeline_activation_support import (
    BUDGET,
    STAMP,
    admit_before_timeline_activation,
    external_turn_rows,
    insert_done_inbound,
    noop_reduce,
    provider_record_path,
    read_indexed_payloads,
    seed_legacy_agent,
    system_note,
    user_inbound,
    write_external_turn,
    write_jsonl,
)
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    pin_cut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline
from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter


async def test_activate_native_cross_compaction_idempotent_and_continues_writing(
    db_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    machine = "activate-native-test"
    agent = seed_legacy_agent(db_conn, harness="meiva", machine=machine)
    _ = insert(db_conn, agent)
    host = uuid4()
    owner = await admit_before_timeline_activation(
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
            system_note("note-1", "Agent identity v1", NoteTag.AGENT_ID),
            user_inbound("in-1", "Before compact question"),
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
        system_note("note-2", "Agent identity v2", NoteTag.AGENT_ID),
        compact_req,
        retained,
        user_inbound("in-2", "After compact question"),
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
            user_inbound("in-3", "Post activation question"),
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
        budget=BUDGET,
        scan_limit=10,
        check_interval_s=0.0,
    )
    prepared = await recovery.prepare(owner, machine)
    record_source = next(src for src in prepared if src.watermark.source_kind == RECORD)
    assert await recovery.store.seal(owner, record_source, uuid4(), reduce=noop_reduce)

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
    agent = seed_legacy_agent(db_conn, harness=harness, machine=machine)
    session_id = str(uuid4())
    record_path = provider_record_path(tmp_path, harness, session_id, cwd)

    key1 = insert_done_inbound(db_conn, agent, "Legacy prompt 1")
    write_external_turn(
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
            created_at=STAMP,
            updated_at=STAMP,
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
    assert read_indexed_payloads(
        db_conn,
        agent,
        harness=harness,
        record_path=record_path,
    ) == ["Legacy prompt 1", "Legacy reply 1"]

    key2 = insert_done_inbound(db_conn, agent, "New prompt 2")
    write_external_turn(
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


async def test_activate_antigravity_preserves_pending_when_only_sidecar_names_input(
    db_url: str, db_conn: psycopg.Connection, tmp_path: Path
) -> None:
    harness = Harness.ANTIGRAVITY
    agent = seed_legacy_agent(db_conn, harness=harness, machine="activate-candidate")
    home = tmp_path / "home"
    cwd = home / "workspaces" / "agent"
    cwd.mkdir(parents=True)
    session_id = str(uuid4())
    record = provider_record_path(tmp_path, harness, session_id, cwd)
    with db_conn.transaction():
        inserted = db_conn.execute(
            """
            INSERT INTO inbound_messages (agent_id,content,source,status,created_at,claimed_at,payload)
            VALUES (%s,'same text','user','claimed',%s,%s,
                    jsonb_build_object(%s::text,%s::text,%s::text,0,%s::text,true,%s::text,'{}'::jsonb))
            RETURNING id
            """,
            (
                agent,
                STAMP,
                STAMP,
                INPUT_KEY_FIELD,
                "wire-candidate",
                EXTERNAL_ATTEMPT_EPOCH,
                EXTERNAL_TIMELINE_PENDING,
                EXTERNAL_ACCEPTED_INPUTS,
            ),
        ).fetchone()
    assert inserted is not None
    write_external_turn(
        record,
        harness=harness,
        session_id=session_id,
        cwd=cwd,
        turn_tag="opaque",
        input_key="wire-candidate",
        prompt="same text",
        reply="Reply with opaque ownership",
        explicit_legacy_marker=False,
    )
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            session_id=session_id,
            cwd=str(cwd),
            model="test-model",
            created_at=STAMP,
            updated_at=STAMP,
            harness=harness,
            generation=1,
        )
    )
    result = await activate_agent(
        db_url, agent, home=home, environ={"HOME": str(tmp_path)}, dry_run=False, new_id=uuid4
    )
    assert result.status is ActivationStatus.ACTIVATED
    stream = active_stream(db_conn, agent)
    assert stream is not None
    events = page(db_conn, agent, stream, first=1, last=stream.last_seq)
    assert [(row.kind, row.turn_id) for row in events] == [("reply", None)]
    assert read_indexed_payloads(db_conn, agent, harness=harness, record_path=record) == [
        "Reply with opaque ownership"
    ]
    assert {row.id for row in list_pending_inbounds(db_conn, agent)} == {inserted[0]}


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
    agent = seed_legacy_agent(db_conn, harness="codex", machine=machine)
    session_id = str(uuid4())
    record_path = provider_record_path(tmp_path, "codex", session_id, cwd)

    key1 = insert_done_inbound(db_conn, agent, "Sealed prompt 1")
    write_jsonl(
        record_path,
        external_turn_rows(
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
    first_cut = pin_cut(record_path, first_end, BUDGET)

    _ = insert(db_conn, agent)
    owner = await admit_before_timeline_activation(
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

    key2 = insert_done_inbound(db_conn, agent, "Unsealed tail prompt 2")
    write_jsonl(
        record_path,
        external_turn_rows(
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
    running_id = seed_legacy_agent(
        db_conn, harness="meiva", machine="m-a", status="running", display_to_user=True
    )
    missing_registry_id = seed_legacy_agent(
        db_conn, harness="antigravity", machine="m-a", status="idling", display_to_user=True
    )
    hidden_id = seed_legacy_agent(
        db_conn, harness="meiva", machine="m-a", status="idling", display_to_user=False
    )
    missing_file_id = seed_legacy_agent(
        db_conn, harness="codex", machine="m-b", status="idling", display_to_user=True
    )
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=missing_file_id,
            session_id=str(uuid4()),
            cwd=str(home / "workspaces" / str(missing_file_id)),
            model="gpt-5",
            created_at=STAMP,
            updated_at=STAMP,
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
