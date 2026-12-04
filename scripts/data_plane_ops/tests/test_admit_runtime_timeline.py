from __future__ import annotations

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
from base.agents.runtime_events.reader import active_stream
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import format_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.db import Database
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.paths import harness_sessions_dir
from scripts.data_plane_ops.tests.runtime_timeline_activation_support import (
    BUDGET,
    admit_before_timeline_activation,
    insert_done_inbound,
    noop_reduce,
    provider_record_path,
    read_indexed_payloads,
    seed_legacy_agent,
    write_external_turn,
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
from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter


async def _seal_record(recovery: RecordRecovery, owner: RuntimeIncarnation, machine: str) -> None:
    prepared = await recovery.prepare(owner, machine)
    source = next(src for src in prepared if src.watermark.source_kind == RECORD)
    assert await recovery.store.seal(owner, source, uuid4(), reduce=noop_reduce)


def _assert_new_publication(db_conn: psycopg.Connection, agent: int, new_offset: int) -> None:
    publications = db_conn.execute(
        """
        SELECT event.start_pos FROM agent_runtime_effects effect
        JOIN agent_runtime_events event USING (agent_id, source_key)
        WHERE effect.agent_id=%s AND effect.kind='publication'
        """,
        (agent,),
    ).fetchall()
    (publication,) = publications
    assert publication[0] > new_offset


def _assert_activation_deferred(db_conn: psycopg.Connection, agent: int) -> None:
    assert active_stream(db_conn, agent) is None
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_record_bindings WHERE agent_id=%s", (agent,)
    ).fetchone() == (0,)
    assert db_conn.execute("SELECT status FROM agents_meta WHERE id=%s", (agent,)).fetchone() == (
        "running",
    )


def _assert_admission_watermark(
    db_conn: psycopg.Connection, agent: int, cutoff: int, stamp: datetime
) -> None:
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
    assert saved[0] < stamp


@pytest.mark.parametrize(
    ("verify_growth", "late_reply"),
    [(0, None), (1, None), (3, None), (0, "after_verify"), (0, "before_input")],
)
@pytest.mark.parametrize("harness", ["antigravity", "codex", "claude_code"])
async def test_admit_external_cuts_history_even_when_old_reply_clock_is_ahead(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    harness: Harness,
    verify_growth: int,
    late_reply: str | None,
) -> None:
    machine = "legacy-admission"
    home = tmp_path / "home"
    cwd = home / "workspaces" / "agent"
    cwd.mkdir(parents=True)
    agent = seed_legacy_agent(db_conn, harness=harness, machine=machine)
    session = str(uuid4())
    path = provider_record_path(tmp_path, harness, session, cwd)
    registry = FileSessionRegistry(harness_sessions_dir(home=home))
    stamp = datetime.now(UTC) + timedelta(milliseconds=500)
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
            turn_tag=f"late-old-{attempts}",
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
    _assert_admission_watermark(db_conn, agent, cutoff, stamp)
    recovery = RecordRecovery(
        RecordStore(
            aops_pool, produce_timeline=RecordTimeline(UserDeliveryMode.NAIVE, UnreadRows())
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
        for text in read_indexed_payloads(
            db_conn, agent, harness=Harness(harness), record_path=path
        )
        if text.endswith("reply")
    ]
    assert replies == (["New reply"] if late_reply is None else ["Late old reply", "New reply"])
    _assert_new_publication(db_conn, agent, new_offset)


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
    writer = await build_checkpointer(
        aops_pool,
        checkpoint_interval=1,
        expected_owner=host,
        stage_timeline=NativeTimelineWriter(UserDeliveryMode.NAIVE, system_clock().now),
    )

    stamp = datetime.now(UTC) + timedelta(milliseconds=500)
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
    assert saved is not None and saved[1] == parent and saved[0] < stamp
    _ = await save(owner, parent, 2, [old, new])
    assert db_conn.execute(
        "SELECT business_key FROM agent_runtime_effects WHERE agent_id=%s AND kind='publication'",
        (agent,),
    ).fetchall() == [("assistant:new-reply:0.0",)]
