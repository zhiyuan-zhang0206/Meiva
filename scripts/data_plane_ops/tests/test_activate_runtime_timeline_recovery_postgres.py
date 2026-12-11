from __future__ import annotations

import asyncio
import json
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import uuid4

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import PreparedRecordActivation, admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from base.agents.messages.harness_input_key import row_input_key
from base.agents.runtime_events.store import append_events
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.seeded_rng import seeded_rng
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.lm.harness.antigravity.timing_store import MAX_SIDECAR_BYTES, store_timings, timing_path
from base.lm.harness.antigravity.trajectory import parse_trajectory
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import BLOCK_BYTES, MAX_BLOCK_BYTES
from base.log import logger
from base.paths import harness_sessions_dir
from base.sessions.tests.poll_until import poll_until_async
from scripts.data_plane_ops.activate_runtime_timeline import ActivationStatus, activate_agent
from scripts.data_plane_ops.tests.runtime_timeline_activation_support import (
    BUDGET,
    provider_record_path,
    write_external_turn,
)
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    external_input_pickup_event,
)
from services.agent_runner.agent_host.scheduling.admission import (
    AdmissionAttempts,
    ReadAdmissionRecord,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ReadBudget,
    SourceCandidate,
    prefix_checkpoint,
)
from services.agent_runner.agent_host.scheduling.record_recovery.launch_sources import (
    prepare_admitted_record,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    TIMING,
    PreparedSource,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore

_STAMP = datetime(2026, 12, 1, 10, 0, tzinfo=UTC).isoformat()
_STAMP_MS = 1796119200000


def _seed_legacy_agent(
    db_conn: psycopg.Connection,
    *,
    harness: str,
    machine: str,
) -> int:
    agent = create_agent(db_conn)
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta (id, status, machine, harness, display_to_user, birth_config) "
            "VALUES (%s, 'idling', %s, %s, TRUE, jsonb_build_object('user_delivery_mode', 'naive'))",
            (agent, machine, harness),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id, seq, harness, switched_by) "
            "VALUES (%s, 0, %s, 'birth')",
            (agent, harness),
        )
    return agent


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        for row in rows:
            _ = handle.write((json.dumps(row) + "\n").encode())


def _insert_done_inbound(db_conn: psycopg.Connection, agent_id: int, content: str) -> int:
    with db_conn.transaction():
        row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, source, status, created_at, claimed_at) "
            "VALUES (%s, %s, 'user', 'done', %s, %s) RETURNING id",
            (agent_id, content, _STAMP, _STAMP),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    return row[0]


def _audit_insert_blocked(conn: psycopg.Connection) -> bool:
    _ = conn.execute("SELECT pg_stat_clear_snapshot()")
    return (
        conn.execute(
            "SELECT 1 FROM pg_stat_activity "
            "WHERE query LIKE 'INSERT INTO audit_events %' "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
        ).fetchone()
        is not None
    )


def _change_record_xattr(path: Path) -> None:
    before = path.stat()
    _ = subprocess.run(  # noqa: S603
        ["/usr/bin/xattr", "-w", "com.meiva.admission-regression", "changed", str(path)],
        check=True,
    )
    after = path.stat()
    assert after.st_ctime_ns != before.st_ctime_ns
    assert (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )


@pytest.mark.parametrize(
    "change",
    [
        "after_preflight",
        "audit_wait",
        pytest.param(
            "xattr",
            marks=pytest.mark.skipif(
                not Path("/usr/bin/xattr").is_file(), reason="requires the macOS xattr tool"
            ),
        ),
    ],
)
async def test_admission_checks_the_provider_record_at_commit(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    change: Literal["after_preflight", "audit_wait", "xattr"],
) -> None:
    machine = "legacy-admission"
    home = tmp_path / "home"
    cwd = home / "workspaces" / "agent"
    cwd.mkdir(parents=True)
    agent = _seed_legacy_agent(db_conn, harness="codex", machine=machine)
    session = str(uuid4())
    path = provider_record_path(tmp_path, "codex", session, cwd)
    stamp = datetime(2026, 12, 4, 12, tzinfo=UTC)
    registry = FileSessionRegistry(harness_sessions_dir(home=home))
    registry.save(
        SessionRecord(
            agent_id=agent,
            session_id=session,
            cwd=str(cwd),
            model="test",
            created_at=stamp.isoformat(),
            updated_at=stamp.isoformat(),
            harness="codex",
            generation=1,
        )
    )
    old_input = row_input_key(_insert_done_inbound(db_conn, agent, "Old prompt"), None)
    write_external_turn(
        path,
        harness="codex",
        session_id=session,
        cwd=cwd,
        turn_tag="old",
        input_key=old_input,
        prompt="Old prompt",
        reply="Old reply",
        stamp=stamp,
    )
    original_cut = path.stat().st_size
    assert original_cut > 0
    _ = insert(db_conn, agent)
    attempts = 0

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
            assert prepared is not None

            def verify() -> None:
                nonlocal attempts
                attempts += 1
                if change == "xattr" and attempts == 1:
                    _change_record_xattr(path)
                prepared.verify()
                if change == "after_preflight" and attempts == 1:
                    _ = path.write_bytes(b"")

            return replace(prepared, verify=verify)

        return before_commit

    admission = AdmissionAttempts(
        seeded_rng(), aops_pool, home=home, prepare_admitted_record=prepare
    )
    claim = partial(admission.claim, agent, machine, uuid4(), db=database, resident=None)
    if change == "audit_wait":
        async with asyncio.TaskGroup() as tasks:
            with db_conn.transaction():
                _ = db_conn.execute("LOCK TABLE audit_events IN SHARE MODE")
                pending = tasks.create_task(claim())
                await poll_until_async(
                    partial(_audit_insert_blocked, db_conn), what="admission audit insert blocked"
                )
                _ = path.write_bytes(b"")
        admitted = pending.result()
    else:
        admitted = await claim()
    assert admitted is not None
    assert attempts == (1 if change == "xattr" else 2)
    cut = original_cut if change == "xattr" else 0
    assert db_conn.execute(
        "SELECT w.legacy_settled_cut, w.complete_position, w.handoff_end "
        "FROM runtime_record_bindings b JOIN runtime_source_watermarks w USING (binding_id) "
        "WHERE b.agent_id=%s AND b.state='active' AND w.source_kind='record'",
        (agent,),
    ).fetchone() == (cut, cut, cut)


async def test_activate_antigravity_persists_prefix_checkpoint_and_recovers_timing_cleanly(
    db_url: str,
    db_conn: psycopg.Connection,
    database: Database,
    aops_pool: AsyncConnectionPool[AsyncConnection],
    tmp_path: Path,
) -> None:
    machine = "activate-prefix-test"
    home = tmp_path / "home"
    agent = _seed_legacy_agent(db_conn, harness="antigravity", machine=machine)
    session_id = str(uuid4())
    cwd = home / "workspaces" / str(agent)
    record_path = (
        tmp_path
        / f".gemini/antigravity-cli/brain/{session_id}/.system_generated/logs/transcript_full.jsonl"
    )

    rows: list[dict[str, object]] = []
    steps: list[dict[str, object]] = []
    for idx in range(25):
        stamp = f"2026-12-01T10:{idx:02d}:00Z"
        thinking = f"reason-{idx}-" + ("r" * 12000)
        rows.append(
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": idx,
                "created_at": stamp,
                "thinking": thinking,
                "content": f"reply-{idx}",
            }
        )
        steps.append(
            {
                "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                "status": "CORTEX_STEP_STATUS_DONE",
                "metadata": {"createdAt": stamp},
                "plannerResponse": {"thinking": thinking, "thinkingDuration": "1.5s"},
            }
        )
    _write_jsonl(record_path, rows)
    assert record_path.stat().st_size > BLOCK_BYTES
    store_timings(
        record_path,
        parse_trajectory(
            {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "numTotalSteps": len(steps),
                "trajectory": {"steps": steps},
            }
        ),
    )
    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            session_id=session_id,
            cwd=str(cwd),
            model="gemini-4-neon",
            created_at=_STAMP,
            updated_at=_STAMP,
            harness="antigravity",
            generation=1,
        )
    )

    outcome = await activate_agent(
        db_url,
        agent,
        home=home,
        environ={"HOME": str(tmp_path)},
        dry_run=False,
        new_id=uuid4,
    )
    assert outcome.status is ActivationStatus.ACTIVATED

    obs_row = db_conn.execute(
        "SELECT w.observation FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id = %s AND w.source_kind = 'record'",
        (agent,),
    ).fetchone()
    db_conn.commit()
    assert obs_row is not None and isinstance(obs_row[0], str)
    checkpoint = prefix_checkpoint(obs_row[0])
    assert checkpoint is not None and checkpoint.complete
    assert checkpoint.checked.position == record_path.stat().st_size

    _ = insert(db_conn, agent)
    owner = await admit_hosted_runtime(aops_pool, agent, machine, uuid4(), db=database)
    assert owner is not None
    prod_budget = ReadBudget(
        max_bytes=BLOCK_BYTES,
        max_rows=256,
        max_prefix_bytes=BLOCK_BYTES,
        max_row_bytes=MAX_BLOCK_BYTES,
        max_sidecar_bytes=MAX_SIDECAR_BYTES,
    )
    scanner = RecordRecovery(
        RecordStore(aops_pool), budget=prod_budget, scan_limit=10, check_interval_s=0
    )

    async def no_effect(
        _conn: AsyncConnection,
        _prepared: PreparedSource,
        _fresh: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        return ()

    warnings: list[str] = []
    sink_id = logger.add(lambda msg: warnings.append(msg.record["message"]), level="WARNING")
    try:
        await OwnerRecordRecovery(scanner, no_effect, uuid4).recover(owner, machine)
    finally:
        logger.remove(sink_id)

    assert warnings == []
    assert await scanner.wake_ids(machine) == []
    timing_pos = db_conn.execute(
        "SELECT w.complete_position FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING (binding_id) "
        "WHERE b.agent_id = %s AND w.source_kind = %s",
        (agent, TIMING),
    ).fetchone()
    db_conn.commit()
    assert timing_pos == (timing_path(record_path).stat().st_size,)


async def _seed_retained_external_pickup(db_url: str, agent: int, inbound: int) -> None:
    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        scope = TimelineScope(0, uuid4(), UserDeliveryMode.NAIVE, True)
        _ = await conn.execute(
            "INSERT INTO agent_runtime_streams (agent_id, epoch, context_id, active) "
            "VALUES (%s, 0, %s, FALSE)",
            (agent, scope.context_id),
        )
        pickup = external_input_pickup_event(agent, scope, inbound, datetime.fromisoformat(_STAMP))
        head = await append_events(conn, agent, 0, (pickup,))
        _ = await conn.execute(
            "UPDATE agent_runtime_streams SET last_seq=%s WHERE agent_id=%s", (head, agent)
        )


@pytest.mark.parametrize("retained_pickup", [False, True])
async def test_activate_external_completes_multi_chunk_prefix_for_large_history(
    db_url: str,
    db_conn: psycopg.Connection,
    tmp_path: Path,
    retained_pickup: bool,
) -> None:
    machine = "activate-large-history-test"
    home = tmp_path / "home"
    agent = _seed_legacy_agent(db_conn, harness="codex", machine=machine)
    session_id = str(uuid4())
    cwd = home / "workspaces" / str(agent)
    record_path = tmp_path / f".codex/sessions/2026/12/01/rollout-{session_id}.jsonl"

    rows: list[dict[str, object]] = [
        {"type": "session_meta", "payload": {"history_mode": "paginated"}}
    ]
    chunk_text = "x" * (512 * 1024)
    for idx in range(36):
        rows.append(
            {
                "timestamp": _STAMP,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": f"filler-{idx}",
                    "started_at_ms": _STAMP_MS,
                    "completed_at_ms": _STAMP_MS,
                    "item": {
                        "type": "AgentMessage",
                        "id": f"a-filler-{idx}",
                        "content": [{"type": "Text", "text": chunk_text}],
                    },
                },
            }
        )
    inbound = _insert_done_inbound(db_conn, agent, "Final tail prompt")
    key = row_input_key(inbound, None)
    if retained_pickup:
        await _seed_retained_external_pickup(db_url, agent, inbound)
    rows.extend(
        [
            {
                "timestamp": _STAMP,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "tail-turn",
                    "started_at_ms": _STAMP_MS,
                    "completed_at_ms": _STAMP_MS,
                    "item": {
                        "type": "UserMessage",
                        "id": "u-tail-turn",
                        "client_id": key,
                        "content": [{"type": "text", "text": "Final tail prompt"}],
                    },
                },
            },
            {
                "timestamp": _STAMP,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "tail-turn",
                    "started_at_ms": _STAMP_MS,
                    "completed_at_ms": _STAMP_MS,
                    "item": {
                        "type": "AgentMessage",
                        "id": "a-tail-turn",
                        "content": [{"type": "Text", "text": "Final tail reply"}],
                    },
                },
            },
        ]
    )
    _write_jsonl(record_path, rows)
    assert record_path.stat().st_size > MAX_BLOCK_BYTES

    FileSessionRegistry(harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            session_id=session_id,
            cwd=str(cwd),
            model="gpt-5",
            created_at=_STAMP,
            updated_at=_STAMP,
            harness="codex",
            generation=1,
        )
    )

    outcome = await activate_agent(
        db_url,
        agent,
        home=home,
        environ={"HOME": str(tmp_path)},
        dry_run=False,
        verify_tail=len(rows) - 1,
        new_id=uuid4,
    )
    assert outcome.status is ActivationStatus.ACTIVATED
    assert outcome.verified_tail == outcome.v1_tail == len(rows) - 1 - retained_pickup
    assert outcome.events_indexed > 0
    if retained_pickup:
        input_rows = db_conn.execute(
            "SELECT kind, visible, started_at FROM agent_runtime_events WHERE agent_id=%s "
            "AND kind IN ('input', 'input_ack') ORDER BY seq",
            (agent,),
        ).fetchall()
        assert input_rows == [
            ("input_ack", True, datetime.fromisoformat(_STAMP)),
            ("input", False, datetime.fromisoformat(_STAMP)),
        ]
