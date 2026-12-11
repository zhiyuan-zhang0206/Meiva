from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from base.db import Database
from services.agent_runner.agent_host.scheduling.record_recovery.files import record_identity
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.tests.history.test_runtime_usage_postgres import (
    USAGE_CLUSTER,
    USAGE_MACHINE,
    create_usage_case,
    ledger_count,
    reduce_without_effects,
    usage_effects,
)
from services.agent_runner.agent_host.tests.history.test_usage_recovery_postgres import (
    record_lines,
    stage_pending,
    usage_scanner,
)
from services.agent_runner.agent_host.timeline.usage_effects import (
    UsageSettlement,
    reconcile_usage_effect,
)

_USAGE_STATE = (
    "SELECT e.state,u.status FROM agent_runtime_effects e "
    "JOIN agent_runtime_usage_receipts u ON u.receipt_id=e.receipt_ref WHERE e.agent_id=%s"
)
_PENDING = ("pending", "pending")
_SAMPLE: dict[str, object] = {
    "type": "token_usage_record",
    "timestamp": "2026-11-30T00:00:00Z",
    "payload": {
        "turn_id": "turn-2",
        "response_id": "unsettled-call",
        "usage": {"input_tokens": 850, "output_tokens": 13},
    },
}


def _opening(
    turn: str,
    ordinal: int | None,
    *,
    parent: str | None = None,
    nested_turn: str | None = None,
) -> dict[str, object]:
    root = parent or turn
    row: dict[str, object] = {
        "type": "event_msg",
        "timestamp": "2026-11-30T00:00:00Z",
        "payload": {
            "type": "task_started",
            "turn_id": turn,
            "root_turn_id": root,
            "turn_attribution": {
                "turn_id": nested_turn or turn,
                "root_turn_id": root,
                "parent_turn_id": parent,
                "turn_trigger": "subagent" if parent else None,
            },
        },
    }
    if ordinal is not None:
        row["ordinal"] = ordinal
    return row


async def test_only_a_sealed_successor_resolves_usage(
    aops_pool: AsyncConnectionPool, db_conn: psycopg.Connection, database: Database, tmp_path: Path
) -> None:
    case = await create_usage_case("codex", db_conn, aops_pool, database)
    path = tmp_path / "provider.jsonl"
    prior = _opening("turn-1", 1)
    opening = _opening("turn-2", 2)
    _ = path.write_text(record_lines(prior, opening, _SAMPLE))
    worker = OwnerRecordRecovery(
        await usage_scanner(aops_pool, case, path), reduce_without_effects, uuid4
    )
    await stage_pending(aops_pool, case)
    await worker.recover(case.incarnation, USAGE_MACHINE)
    (effect,) = usage_effects(db_conn, case.agent)
    settle = UsageSettlement(lambda _: None, lambda _: True, USAGE_CLUSTER)
    for header, expected in (
        (_opening("child", 3, parent="turn-2"), _PENDING),
        (prior, _PENDING),
        (_opening("turn-3", 4, nested_turn="different-turn"), _PENDING),
        (_opening("turn-4", 5), ("missing_evidence", "missing")),
    ):
        with path.open("a") as stream:
            _ = stream.write(record_lines(header))
        assert not await reconcile_usage_effect(aops_pool, settle, effect)
        assert db_conn.execute(_USAGE_STATE, (case.agent,)).fetchone() == _PENDING
        db_conn.commit()
        await worker.recover(case.incarnation, USAGE_MACHINE)
        assert not await reconcile_usage_effect(aops_pool, settle, effect)
        assert db_conn.execute(_USAGE_STATE, (case.agent,)).fetchone() == expected
        db_conn.commit()
    assert not await reconcile_usage_effect(aops_pool, settle, effect)
    assert ledger_count(db_conn, case.agent) == 0


@pytest.mark.parametrize("old_root_reanchored", [True, False])
async def test_uncertain_original_or_successor_leaves_usage_pending(
    aops_pool: AsyncConnectionPool,
    db_conn: psycopg.Connection,
    database: Database,
    tmp_path: Path,
    old_root_reanchored: bool,
) -> None:
    case = await create_usage_case("codex", db_conn, aops_pool, database)
    path = tmp_path / "provider.jsonl"
    prior = _opening("turn-1", 1)
    terminal: dict[str, object] = {
        "type": "event_msg",
        "ordinal": 2,
        "payload": {"type": "task_complete", "turn_id": "turn-1"},
    }
    opening = _opening("turn-2", 3 if old_root_reanchored else None)
    _ = path.write_text(record_lines(prior, terminal, opening, _SAMPLE))
    worker = OwnerRecordRecovery(
        await usage_scanner(aops_pool, case, path), reduce_without_effects, uuid4
    )
    await stage_pending(aops_pool, case)
    await worker.recover(case.incarnation, USAGE_MACHINE)
    (effect,) = usage_effects(db_conn, case.agent)
    db_conn.commit()

    if old_root_reanchored:
        prelude: dict[str, object] = {
            "type": "note",
            "ordinal": 20,
            "content": "longer replaced prefix",
        }
        _ = path.write_text(record_lines(prelude, terminal, opening, _SAMPLE, prior))
    else:
        with path.open("a") as stream:
            _ = stream.write(record_lines(_opening("turn-3", 10)))
    await worker.recover(case.incarnation, USAGE_MACHINE)
    assert db_conn.execute(
        "SELECT w.complete_position FROM runtime_source_watermarks w "
        "JOIN runtime_record_bindings b USING(binding_id) "
        "WHERE b.agent_id=%s AND w.source_kind='record'",
        (case.agent,),
    ).fetchone() == (path.stat().st_size,)
    if old_root_reanchored:
        _assert_older_root_moved_after_opening(db_conn, case.agent, prior, opening)
    db_conn.commit()
    settle = UsageSettlement(lambda _: None, lambda _: True, USAGE_CLUSTER)
    assert not await reconcile_usage_effect(aops_pool, settle, effect)
    assert db_conn.execute(_USAGE_STATE, (case.agent,)).fetchone() == _PENDING
    assert ledger_count(db_conn, case.agent) == 0


def _assert_older_root_moved_after_opening(
    db_conn: psycopg.Connection, agent: int, prior: dict[str, object], opening: dict[str, object]
) -> None:
    old_key, current_key = record_identity("codex", prior), record_identity("codex", opening)
    coords = db_conn.execute(
        "SELECT fact_key,source_offset,first_sealed_order FROM runtime_source_facts "
        "JOIN runtime_record_bindings USING(binding_id) "
        "WHERE agent_id=%s AND fact_key=ANY(%s)",
        (agent, [old_key, current_key]),
    ).fetchall()
    by_key = {key: (offset, order) for key, offset, order in coords}
    old_offset, old_order = by_key[old_key]
    current_offset, current_order = by_key[current_key]
    assert old_offset > current_offset
    assert old_order < current_order
