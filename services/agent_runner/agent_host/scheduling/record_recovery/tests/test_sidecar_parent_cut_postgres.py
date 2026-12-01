from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg_pool import AsyncConnectionPool

from base.db import create_agent
from base.lm.harness.antigravity.timing_store import store_timings, timing_path
from base.lm.harness.antigravity.trajectory import parse_trajectory
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import sources_for
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
    RECORD,
    TIMING,
    BindingSpec,
    PreparedSource,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import (
    RecordRecovery,
    route_sidecar,
)
from services.agent_runner.agent_host.scheduling.record_recovery.sidecars import read_input_ledger
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore

_MACHINE = "sidecar-parent-cut-test"
_SESSION = "eeaa4998-f58e-4e98-bdd1-10b7ab7d288d"


@contextmanager
def _capture_warnings() -> Generator[list[str]]:
    messages: list[str] = []
    sink_id = logger.add(
        lambda message: messages.append(message.record["message"]),
        level="WARNING",
    )
    try:
        yield messages
    finally:
        logger.remove(sink_id)


def _put_owner(conn: psycopg.Connection, agent: int) -> RuntimeIncarnation:
    admission = RuntimeIncarnation(agent, uuid4(), uuid4())
    _ = conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness,runtime_generation,runtime_owner) "
        "VALUES (%s,'running',%s,'antigravity',%s,%s) ON CONFLICT (id) DO UPDATE "
        "SET runtime_generation=EXCLUDED.runtime_generation,runtime_owner=EXCLUDED.runtime_owner",
        (agent, _MACHINE, admission.generation, admission.owner),
    )
    conn.commit()
    return admission


def _activate_binding(conn: psycopg.Connection, owner: RuntimeIncarnation) -> BindingSpec:
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs "
        "(agent_id,seq,harness,session_id,source_start,switched_by) "
        "VALUES (%s,0,'antigravity',%s,0,'birth')",
        (owner.agent_id, _SESSION),
    )
    conn.commit()
    return BindingSpec(uuid4(), owner.agent_id, 0, _SESSION, "antigravity", _MACHINE, 0, 1)


def _append_turn(
    record: Path,
    *,
    key: str,
    prompt: str,
    step_index: int,
    created_at: str,
    thinking: str,
    duration: str,
    prior_steps: list[dict[str, object]],
) -> tuple[int, int]:
    start = record.stat().st_size if record.exists() else 0
    user_line = (
        json.dumps({"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>"})
        + "\n"
    ).encode()
    planner_offset = start + len(user_line)
    planner_line = (
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": step_index,
                "created_at": created_at,
                "thinking": thinking,
                "content": f"reply-{step_index}",
            }
        )
        + "\n"
    ).encode()
    tool_line = (
        json.dumps({"type": "TOOL_RESULT", "step_index": step_index, "output": "x" * 240}) + "\n"
    ).encode()
    with record.open("ab") as handle:
        _ = handle.write(user_line + planner_line + tool_line)
    ledger = inputs_path(record)
    record_sent_input(
        ledger, key=key, min_offset=start, text_sha256=text_sha256(prompt), image_count=0
    )
    record_bound_inputs(ledger, {start: key})
    prior_steps.append(
        {
            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
            "status": "CORTEX_STEP_STATUS_DONE",
            "metadata": {"createdAt": created_at},
            "plannerResponse": {"thinking": thinking, "thinkingDuration": duration},
        }
    )
    snapshot = parse_trajectory(
        {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "numTotalSteps": len(prior_steps),
            "trajectory": {"steps": list(prior_steps)},
        }
    )
    store_timings(record, snapshot)
    return start, planner_offset


async def _register_antigravity(
    store: RecordStore,
    owner: RuntimeIncarnation,
    binding: BindingSpec,
    record: Path,
) -> None:
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(
                RECORD, f"antigravity:{_SESSION}", record, _SESSION, ZERO_CUT, ZERO_CUT, ZERO_CUT
            ),
            SourceRegistration(
                TIMING,
                f"antigravity:{_SESSION}:{TIMING}",
                timing_path(record),
                _SESSION,
                ZERO_CUT,
                ZERO_CUT,
                ZERO_CUT,
            ),
            SourceRegistration(
                LEDGER,
                f"antigravity:{_SESSION}:{LEDGER}",
                inputs_path(record),
                _SESSION,
                ZERO_CUT,
                ZERO_CUT,
                ZERO_CUT,
            ),
        ),
        writer_closed=True,
    )


def _assert_converged_watermarks(
    conn: psycopg.Connection, binding: BindingSpec, record: Path
) -> None:
    watermarks = dict(
        conn.execute(
            "SELECT source_kind, complete_position FROM runtime_source_watermarks "
            "WHERE binding_id=%s",
            (binding.binding_id,),
        ).fetchall()
    )
    conn.commit()
    assert watermarks[RECORD] == record.stat().st_size
    assert watermarks[LEDGER] == inputs_path(record).stat().st_size
    assert watermarks[TIMING] == timing_path(record).stat().st_size


async def test_owner_recovery_converges_parent_and_sidecars_across_prefix_passes_without_warnings(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
) -> None:
    assert db_conn.info.server_version // 10_000 == 17
    record = tmp_path / "transcript_full.jsonl"
    record.touch()
    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_binding(db_conn, owner)
    store = RecordStore(aops_pool)
    await _register_antigravity(store, owner, binding, record)

    budget = ReadBudget(max_bytes=512, max_rows=2, max_prefix_bytes=450)
    scanner = RecordRecovery(store, budget=budget, scan_limit=10, check_interval_s=0)
    observed: list[tuple[str, str]] = []

    async def reduce(
        _conn: psycopg.AsyncConnection,
        prepared: PreparedSource,
        fresh: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        observed.extend((prepared.watermark.source_kind, item.key) for item in fresh)
        return ()

    owner_recovery = OwnerRecordRecovery(scanner, reduce, uuid4)
    steps: list[dict[str, object]] = []

    _ = _append_turn(
        record,
        key="inbound-1",
        prompt="first antigravity turn with enough payload to exceed prefix budget",
        step_index=0,
        created_at="2026-12-01T11:28:40Z",
        thinking="first reasoning block for turn one",
        duration="1.5s",
        prior_steps=steps,
    )
    assert record.stat().st_size > budget.max_prefix_bytes

    with _capture_warnings() as warnings:
        await owner_recovery.recover(owner, _MACHINE)
    assert warnings == []
    assert await scanner.wake_ids(_MACHINE) == []

    _ = _append_turn(
        record,
        key="inbound-2",
        prompt="second antigravity turn after prefix exceeds multiple verification passes",
        step_index=1,
        created_at="2026-12-01T11:30:00Z",
        thinking="second reasoning block for turn two",
        duration="2.25s",
        prior_steps=steps,
    )
    assert record.stat().st_size > 2 * budget.max_prefix_bytes

    with _capture_warnings() as warnings:
        await owner_recovery.recover(owner, _MACHINE)
    assert warnings == []
    assert await scanner.wake_ids(_MACHINE) == []

    _assert_converged_watermarks(db_conn, binding, record)
    assert [key for kind, key in observed if kind == LEDGER] == [
        "bound:inbound-1",
        "bound:inbound-2",
    ]
    assert sum(1 for kind, _ in observed if kind == TIMING) == 2


async def test_scanner_defers_sidecars_until_parent_catches_up_and_still_rejects_unproven_offset(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
) -> None:
    record = tmp_path / "transcript_full.jsonl"
    record.touch()
    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_binding(db_conn, owner)
    store = RecordStore(aops_pool)
    await _register_antigravity(store, owner, binding, record)

    budget = ReadBudget(max_bytes=8192, max_rows=32, max_prefix_bytes=8192)
    scanner = RecordRecovery(store, budget=budget, scan_limit=10, check_interval_s=0)
    steps: list[dict[str, object]] = []
    _ = _append_turn(
        record,
        key="inbound-1",
        prompt="parent and sidecars arrive together",
        step_index=0,
        created_at="2026-12-01T11:28:40Z",
        thinking="thought",
        duration="1s",
        prior_steps=steps,
    )

    async def no_effect(
        _conn: psycopg.AsyncConnection,
        _prepared: PreparedSource,
        _fresh: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        return ()

    with _capture_warnings() as warnings:
        first_pass = await scanner.prepare(owner, _MACHINE)
    assert warnings == []
    assert [item.watermark.source_kind for item in first_pass] == [RECORD]
    assert await store.seal(owner, first_pass[0], uuid4(), reduce=no_effect)

    with _capture_warnings() as warnings:
        second_pass = await scanner.prepare(owner, _MACHINE)
    assert warnings == []
    assert {item.watermark.source_kind for item in second_pass} == {TIMING, LEDGER}
    for item in second_pass:
        assert await store.seal(owner, item, uuid4(), reduce=no_effect)
    assert await scanner.wake_ids(_MACHINE) == []

    ledger = inputs_path(record)
    before_ledger_pos = ledger.stat().st_size
    bogus_offset = record.stat().st_size + 128
    record_bound_inputs(ledger, {bogus_offset: "inbound-bogus"})

    with _capture_warnings() as warnings:
        failed_pass = await scanner.prepare(owner, _MACHINE)
    assert failed_pass == []
    assert any("sidecar arrived ahead of its parent source cut" in msg for msg in warnings)

    owner_recovery = OwnerRecordRecovery(scanner, no_effect, uuid4)
    with _capture_warnings() as warnings:
        await owner_recovery.recover(owner, _MACHINE)
    assert len(warnings) == 1
    assert "sidecar arrived ahead of its parent source cut" in warnings[0]
    pos = db_conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks "
        "WHERE binding_id=%s AND source_kind=%s",
        (binding.binding_id, LEDGER),
    ).fetchone()
    db_conn.commit()
    assert pos == (before_ledger_pos,)


async def test_concurrent_parent_growth_during_sidecar_prepare_defers_quietly(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
) -> None:
    record = tmp_path / "transcript_full.jsonl"
    record.touch()
    owner = _put_owner(db_conn, create_agent(db_conn))
    binding = _activate_binding(db_conn, owner)
    store = RecordStore(aops_pool)
    await _register_antigravity(store, owner, binding, record)

    budget = ReadBudget(max_bytes=8192, max_rows=32, max_prefix_bytes=8192)
    scanner = RecordRecovery(store, budget=budget, scan_limit=10, check_interval_s=0)
    steps: list[dict[str, object]] = []
    _ = _append_turn(
        record,
        key="inbound-1",
        prompt="initial settled turn",
        step_index=0,
        created_at="2026-12-01T11:28:40Z",
        thinking="first",
        duration="1s",
        prior_steps=steps,
    )

    async def no_effect(
        _conn: psycopg.AsyncConnection,
        _prepared: PreparedSource,
        _fresh: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        return ()

    owner_recovery = OwnerRecordRecovery(scanner, no_effect, uuid4)
    await owner_recovery.recover(owner, _MACHINE)
    assert await scanner.wake_ids(_MACHINE) == []

    async with aops_pool.connection() as conn:
        watermarks_before = {
            source.source_kind: source for source in await sources_for(conn, [binding.binding_id])
        }
    stale_main = watermarks_before[RECORD]
    stale_ledger = watermarks_before[LEDGER]

    _ = _append_turn(
        record,
        key="inbound-2",
        prompt="concurrent turn written mid-scan",
        step_index=1,
        created_at="2026-12-01T11:29:40Z",
        thinking="second",
        duration="1s",
        prior_steps=steps,
    )
    ledger_batch = read_input_ledger(inputs_path(record), stale_ledger.cut, end=None, budget=budget)
    assert route_sidecar(stale_main, ledger_batch, budget) is None

    with _capture_warnings() as warnings:
        await owner_recovery.recover(owner, _MACHINE)
    assert warnings == []
    assert await scanner.wake_ids(_MACHINE) == []
    _assert_converged_watermarks(db_conn, binding, record)
