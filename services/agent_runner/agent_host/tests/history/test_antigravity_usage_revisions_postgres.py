from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from base.api_contracts.usage import UsageLedger
from base.clock.tests.manual_timers import ManualTimers
from base.db import Database
from base.db.usage_ledger import usage_writer
from base.lm.catalog import ModelCatalog
from base.lm.pricing.usage_snapshot import UsagePricing
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from services.agent_runner.agent_host.scheduling.record_recovery.files import record_identity
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.tests.history.test_runtime_usage_postgres import (
    USAGE_CLUSTER,
    USAGE_MACHINE,
    USAGE_MODEL,
    create_usage_case,
    provider_turn_open,
    reduce_without_effects,
    usage_entry,
)
from services.agent_runner.agent_host.tests.history.test_usage_recovery_postgres import (
    model_catalog as model_catalog,
)
from services.agent_runner.agent_host.tests.history.test_usage_recovery_postgres import (
    multistep_rows,
    record_lines,
    settle_after_restart,
    stage_pending,
    usage_scanner,
)


@pytest.mark.parametrize(
    ("repair", "variant"),
    [
        *(
            pytest.param(repair, variant, id=f"{variant}-{mode}")
            for repair, mode in ((False, "append"), (True, "repaired-prefix"))
            for variant in (
                "zero-revision",
                "zero-only",
                "prior-opening-replay",
                "prior-terminal-replay",
            )
        ),
        pytest.param(True, "relocated-opening", id="relocated-opening"),
        pytest.param(True, "relocated-terminal", id="relocated-terminal"),
        pytest.param(True, "identityless-opening", id="relocated-terminal-identityless-opening"),
    ],
)
async def test_antigravity_usage_preserves_current_turn_call_slots(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    model_catalog: ModelCatalog,
    tmp_path: Path,
    repair: bool,
    variant: str,
) -> None:
    case = await create_usage_case("antigravity", db_conn, aops_pool, database)
    path = tmp_path / "parent.jsonl"
    _, prior_opening = provider_turn_open("antigravity", "turn-1")
    _, opening = provider_turn_open("antigravity", "turn-2")
    step, final = multistep_rows("antigravity")
    prior_final = {**final, "input_tokens": 750, "output_tokens": 19}
    prior_opening, prior_final, opening, step, final = (
        {**row, "step_index": index}
        for index, row in enumerate((prior_opening, prior_final, opening, step, final), 1)
    )
    if variant == "identityless-opening":
        _ = opening.pop("step_index")
    zero = {**step, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
    stage = zero if variant == "zero-only" else step
    replay = {
        "zero-revision": zero,
        "zero-only": zero,
        "prior-opening-replay": prior_opening,
        "prior-terminal-replay": {**prior_final, "content": "revised earlier answer"},
        "relocated-opening": prior_opening,
        "relocated-terminal": prior_final,
        "identityless-opening": prior_final,
    }[variant]

    prelude: dict[str, object] = {"type": "GENERIC", "step_index": 0, "content": "original"}
    _ = path.write_text(record_lines(prelude, prior_opening, prior_final, opening, stage))
    scanner = await usage_scanner(aops_pool, case, path)
    ledger = UsageLedger(
        usage_writer(database.connect), lambda: USAGE_MACHINE, USAGE_CLUSTER, lambda: uuid4().hex
    )
    now = usage_entry(case, 0).occurred_at
    pricing = UsagePricing.capture(USAGE_MODEL, model_catalog.prices, ledger, now, now).encode()
    await stage_pending(aops_pool, case, pricing=pricing)
    recovery = OwnerRecordRecovery(scanner, reduce_without_effects, uuid4)
    await recovery.recover(case.incarnation, USAGE_MACHINE)
    if repair:
        prelude["content"] = "a much longer first source record"
        before_opening = _rewritten_prefix(prelude, prior_opening, prior_final, variant)
        _ = path.write_text(before_opening + record_lines(opening, stage, replay, final))
    else:
        with path.open("a") as stream:
            _ = stream.write(record_lines(replay, final))
    await recovery.recover(case.incarnation, USAGE_MACHINE)
    if variant in ("relocated-opening", "relocated-terminal", "identityless-opening"):
        moved = db_conn.execute(
            "SELECT f.source_offset,u.record_start,w.complete_position "
            "FROM agent_runtime_usage_receipts u "
            "JOIN runtime_source_facts f USING (binding_id) "
            "JOIN runtime_source_watermarks w USING (binding_id,source_kind) "
            "WHERE u.agent_id=%s AND f.source_kind='record' AND f.fact_key=%s",
            (case.agent, record_identity("antigravity", replay)),
        ).fetchone()
        assert moved is not None and moved[0] > moved[1] and moved[2] == path.stat().st_size
        db_conn.commit()
    await settle_after_restart(case, aops_pool, db_conn, database, before_recovery=1)

    first = (0, 0) if variant == "zero-only" else (201, 17)
    assert db_conn.execute(
        "SELECT call_id,tokens_in,tokens_out FROM llm_usage_ledger WHERE agent_id=%s ORDER BY call_id",
        (case.agent,),
    ).fetchall() == [(case.call(0), *first), (case.call(1), 850, 13)]
    assert db_conn.execute(
        "SELECT business_key,status FROM agent_runtime_usage_receipts "
        "WHERE agent_id=%s ORDER BY business_key",
        (case.agent,),
    ).fetchall() == [(case.call(0), "complete"), (case.call(1), "complete")]


def _rewritten_prefix(
    prelude: dict[str, object],
    prior_opening: dict[str, object],
    prior_final: dict[str, object],
    variant: str,
) -> str:
    prefix = record_lines(prelude)
    if variant == "identityless-opening":
        variant = "relocated-terminal"
    for row, name in ((prior_opening, "relocated-opening"), (prior_final, "relocated-terminal")):
        line = record_lines(row)
        prefix += "\x00" * (len(line.encode()) - 1) + "\n" if variant == name else line
    return prefix


async def test_reanchor_defers_when_pending_usage_opening_was_erased(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
    loguru_records: LogRecords,
) -> None:
    case = await create_usage_case("antigravity", db_conn, aops_pool, database)
    path = tmp_path / "erased-opening.jsonl"
    _, opening = provider_turn_open("antigravity", "turn-2")
    step, final = multistep_rows("antigravity")
    prelude: dict[str, object] = {"type": "GENERIC", "step_index": 0, "content": "original"}
    opening, step, final = (
        {**row, "step_index": index} for index, row in enumerate((opening, step, final), 1)
    )
    original = record_lines(prelude, opening, step).encode()
    _ = path.write_bytes(original)
    timers = ManualTimers()
    scanner = await usage_scanner(aops_pool, case, path, timers=timers)
    await stage_pending(aops_pool, case)
    recovery = OwnerRecordRecovery(scanner, reduce_without_effects, uuid4)
    await recovery.recover(case.incarnation, USAGE_MACHINE)
    before = db_conn.execute(
        "SELECT record_start,seal_id FROM agent_runtime_usage_receipts WHERE agent_id=%s",
        (case.agent,),
    ).fetchone()
    assert before and before[0] == len(record_lines(prelude).encode()) and before[1]
    db_conn.commit()

    _ = path.write_text(record_lines(prelude) + "\x00\n" + record_lines(step, final))
    await recovery.recover(case.incarnation, USAGE_MACHINE)
    timers.advance(300)
    await recovery.recover(case.incarnation, USAGE_MACHINE)
    [alert] = loguru_records.extras(event="record_recovery_stalled")
    assert "pending usage receipt" in str(alert["reason"])
    assert db_conn.execute(
        "SELECT w.complete_position,u.record_start,u.seal_id "
        "FROM agent_runtime_usage_receipts u JOIN runtime_source_watermarks w "
        "ON w.binding_id=u.binding_id AND w.source_kind='record' WHERE u.agent_id=%s",
        (case.agent,),
    ).fetchone() == (len(original), *before)
