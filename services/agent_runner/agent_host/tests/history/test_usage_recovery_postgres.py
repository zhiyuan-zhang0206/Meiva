import json
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.runtime.external.harness_activity import stage_turn_usage
from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import Harness
from base.api_contracts.usage import (
    ExternalUsageStage,
    ExternalUsageTurn,
    ReceiptFallbackReporter,
    ReceiptSubmission,
    ScheduledUsageReceipt,
    UsageEvidence,
    UsageEvidenceStatus,
    UsageLedger,
    UsageLedgerEntry,
    UsageReceiptSubmitter,
)
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.db.usage_ledger import read_usage_row, usage_writer
from base.lm.catalog import CatalogBuilder, ModelCatalog
from base.lm.harness import Usage
from base.lm.harness.engine import HarnessTurn
from base.lm.pricing.archive import load_archive
from base.lm.pricing.usage_snapshot import UsagePricing
from base.lm.usage.receipt import UsageReceiptStore
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT, ReadBudget
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.tests.history.test_runtime_usage_postgres import (
    PROVIDER_SESSION,
    USAGE_CLUSTER,
    USAGE_MACHINE,
    USAGE_MODEL,
    UsageCase,
    create_usage_case,
    ledger_count,
    provider_turn_open,
    reduce_without_effects,
    seal_native_usage_fixture,
    usage_effects,
    usage_entry,
)
from services.agent_runner.agent_host.tests.history.test_runtime_usage_postgres import (
    usage_case as usage_case,
)
from services.agent_runner.agent_host.timeline.usage import stage_external_usage
from services.agent_runner.agent_host.timeline.usage_effects import (
    UsageSettlement,
    reconcile_usage_effect,
)
from services.agent_runner.agent_host.timeline.usage_recovery import read_checkpoint_usage


@pytest.fixture
def model_catalog() -> ModelCatalog:
    return CatalogBuilder(load_archive()).build()


@pytest.fixture(params=["codex", "claude_code", "antigravity"])
async def external_usage_case(
    request: pytest.FixtureRequest,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> UsageCase:
    return await create_usage_case(str(request.param), db_conn, aops_pool, database)


async def _scanner(pool: AsyncConnectionPool, case: UsageCase, path: Path) -> RecordRecovery:
    binding = BindingSpec(
        uuid4(), case.agent, 0, PROVIDER_SESSION, case.harness, USAGE_MACHINE, 0, 7
    )
    source = SourceRegistration(
        "record", PROVIDER_SESSION, path, "v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
    )
    store = RecordStore(pool)
    assert await store.register(case.incarnation, binding, sources=(source,), writer_closed=True)
    return RecordRecovery(
        store, budget=ReadBudget(4096, 32, 4096), scan_limit=8, check_interval_s=0
    )


def _lines(*rows: dict[str, object]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


async def _stage_pending(
    pool: AsyncConnectionPool,
    case: UsageCase,
    *,
    generation: int = 7,
    pricing: str | None = None,
) -> None:
    key, _ = provider_turn_open(case.harness, "turn-2")
    evidence = UsageEvidence(case.call(0), USAGE_MODEL, UsageEvidenceStatus.PENDING)
    result = await stage_external_usage(
        pool,
        case.incarnation,
        ExternalUsageTurn(PROVIDER_SESSION, generation, "turn-2", (evidence,), key, pricing),
    )
    assert result is ExternalUsageStage.STAGED


@pytest.mark.parametrize("generation", [7, 8])
async def test_b4_only_seals_usage_in_its_original_cut_and_generation(
    external_usage_case: UsageCase,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    generation: int,
) -> None:
    case = external_usage_case
    path = tmp_path / "parent.jsonl"
    _, first = provider_turn_open(case.harness, "turn-1")
    _, second = provider_turn_open(case.harness, "turn-2")
    _ = path.write_text(_lines(first))
    scanner = await _scanner(aops_pool, case, path)
    (earlier,) = await scanner.prepare(case.incarnation, USAGE_MACHINE)
    _ = path.write_text(_lines(first, second))
    await _stage_pending(aops_pool, case, generation=generation)
    assert await scanner.store.seal(
        case.incarnation, earlier, uuid4(), reduce=reduce_without_effects
    )
    assert usage_effects(db_conn, case.agent) == []
    db_conn.commit()

    (later,) = await scanner.prepare(case.incarnation, USAGE_MACHINE)
    seal_id = uuid4()
    assert await scanner.store.seal(case.incarnation, later, seal_id, reduce=reduce_without_effects)
    row = db_conn.execute(
        "SELECT seal_id,record_start FROM agent_runtime_usage_receipts WHERE agent_id=%s",
        (case.agent,),
    ).fetchone()
    expected = (seal_id, len(_lines(first).encode())) if generation == 7 else (None, None)
    assert row == expected


def _terminal_rows(harness: str, *, metered: bool) -> tuple[dict[str, object], ...]:
    stamp = "2026-11-30T00:00:00Z"
    if harness == "codex":
        usage: dict[str, object] = {
            "type": "token_usage_record",
            "timestamp": stamp,
            "payload": {
                "turn_id": "turn-2",
                "response_id": "original-model-call",
                "usage": {"input_tokens": 850, "output_tokens": 13},
            },
        }
        end: dict[str, object] = {
            "type": "event_msg",
            "timestamp": stamp,
            "payload": {"type": "task_complete", "turn_id": "turn-2"},
        }
        return (usage, end) if metered else (end,)
    if harness == "claude_code":
        message: dict[str, object] = {
            "id": "original-model-call",
            "role": "assistant",
            "model": USAGE_MODEL,
            "content": [{"type": "text", "text": "provider body"}],
            "stop_reason": "end_turn",
        }
        message["usage"] = (
            {"input_tokens": 850, "output_tokens": 13} if metered else {"input_tokens": 850}
        )
        return ({"type": "assistant", "uuid": "reply", "timestamp": stamp, "message": message},)
    row: dict[str, object] = {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": stamp,
        "content": "provider body",
    }
    if metered:
        row.update(input_tokens=850, output_tokens=13)
    return (row,)


async def _seal_recoverable_source(
    pool: AsyncConnectionPool,
    db_conn: psycopg.Connection,
    case: UsageCase,
    path: Path,
    pricing: str,
    *,
    metered: bool,
    source_available: bool,
) -> None:
    if case.harness == "meiva":
        checkpoint = await seal_native_usage_fixture(
            pool, case, recovery_pricing=pricing, metered=metered
        )
        if not source_available:
            _ = db_conn.execute(
                "DELETE FROM checkpoints WHERE thread_id=%s AND checkpoint_id=%s",
                (str(case.agent), checkpoint),
            )
            db_conn.commit()
        return
    _, opening = provider_turn_open(case.harness, "turn-2")
    _ = path.write_text(_lines(opening))
    scanner = await _scanner(pool, case, path)
    await _stage_pending(pool, case, pricing=pricing)
    (first,) = await scanner.prepare(case.incarnation, USAGE_MACHINE)
    assert await scanner.store.seal(case.incarnation, first, uuid4(), reduce=reduce_without_effects)
    with path.open("a") as stream:
        _ = stream.write(_lines(*_terminal_rows(case.harness, metered=metered)))
    (second,) = await scanner.prepare(case.incarnation, USAGE_MACHINE)
    assert await scanner.store.seal(
        case.incarnation, second, uuid4(), reduce=reduce_without_effects
    )
    if metered:
        binding = BindingSpec(
            second.binding.binding_id,
            case.agent,
            0,
            PROVIDER_SESSION,
            case.harness,
            USAGE_MACHINE,
            0,
            7,
        )
        await scanner.store.close(case.incarnation, binding, {"record": second.batch.cut})
        if not source_available:
            path.unlink()
        else:
            _, later = provider_turn_open(case.harness, "turn-3")
            with path.open("a") as stream:
                _ = stream.write(_lines(later))


@pytest.mark.parametrize(
    ("metered", "source_available"),
    [(True, True), (False, True), (True, False)],
    ids=["metered", "no-metering", "source-retired"],
)
async def test_restarted_consumer_reads_original_source_or_records_missing_evidence(
    usage_case: UsageCase,
    aops_pool: AsyncConnectionPool,
    db_conn: psycopg.Connection,
    database: Database,
    model_catalog: ModelCatalog,
    tmp_path: Path,
    metered: bool,
    source_available: bool,
) -> None:
    case = usage_case
    original = usage_entry(case, 0)
    ledger = UsageLedger(
        usage_writer(database.connect), lambda: USAGE_MACHINE, USAGE_CLUSTER, lambda: case.call(0)
    )
    pricing = UsagePricing.capture(
        USAGE_MODEL, model_catalog.prices, ledger, original.occurred_at, original.occurred_at
    )
    await _seal_recoverable_source(
        aops_pool,
        db_conn,
        case,
        tmp_path / "provider.jsonl",
        pricing.encode(),
        metered=metered,
        source_available=source_available,
    )
    recovered = metered and source_available
    first = usage_effects(db_conn, case.agent)[0]
    assert ledger_count(db_conn, case.agent) == 0
    successor = await admit_hosted_runtime(
        aops_pool, case.agent, USAGE_MACHINE, uuid4(), db=database
    )
    assert successor is not None and successor.write_lease != case.incarnation.write_lease

    read = partial(read_usage_row, database.connect)
    with database.pool(min_size=0, max_size=1, timeout=2, row_factory=dict_row) as checkpoint_pool:
        async with database.async_pool(
            AsyncConnectionPool, min_size=0, max_size=1, timeout=2
        ) as pool:
            consumer = UsageSettlement(
                read,
                ledger.write_usage_row,
                USAGE_CLUSTER,
                checkpoint=partial(read_checkpoint_usage, checkpoint_pool.connection),
            )
            assert await reconcile_usage_effect(pool, consumer, first) is recovered
            assert await reconcile_usage_effect(pool, consumer, first) is recovered
    assert ledger_count(db_conn, case.agent) == int(recovered)
    state = db_conn.execute(
        "SELECT state FROM agent_runtime_effects WHERE agent_id=%s AND business_key=%s",
        (case.agent, first.business_key),
    ).fetchone()
    assert state == (("acked" if recovered else "missing_evidence"),)
    entry = read(first.business_key)
    if recovered:
        assert entry is not None and entry.cost_usd is not None and entry.cost_usd > Decimal(0)
        assert (entry.tokens_in, entry.tokens_out, entry.occurred_at) == (
            850,
            13,
            original.occurred_at,
        )
        assert (
            entry.price_snapshot == pricing.apply(replace(original, cache_read=None)).price_snapshot
        )
    else:
        assert entry is None


@pytest.mark.parametrize("fenced", [True, False], ids=["fenced", "compatibility"])
async def test_only_compatibility_can_write_legacy_sqlite_receipt(
    external_usage_case: UsageCase,
    aops_pool: AsyncConnectionPool,
    db_conn: psycopg.Connection,
    database: Database,
    model_catalog: ModelCatalog,
    tmp_path: Path,
    fenced: bool,
) -> None:
    case = external_usage_case
    if fenced:
        successor = await admit_hosted_runtime(
            aops_pool, case.agent, USAGE_MACHINE, uuid4(), db=database
        )
        assert successor is not None and successor.write_lease != case.incarnation.write_lease
    else:
        _ = db_conn.execute(
            "UPDATE agent_runtime_streams SET active=false WHERE agent_id=%s", (case.agent,)
        )
        db_conn.commit()
    spool = UsageReceiptStore(tmp_path, USAGE_CLUSTER)

    def submit(
        entry: UsageLedgerEntry, *, report_fallback: ReceiptFallbackReporter | None = None
    ) -> ReceiptSubmission:
        spool.stage(entry)
        return ReceiptSubmission.STAGED

    def schedule(
        entry: UsageLedgerEntry, write: UsageReceiptSubmitter, observe: Callable[[], None]
    ) -> Future[None]:
        _ = write(entry)
        observe()
        future = Future[None]()
        future.set_result(None)
        return future

    ledger = UsageLedger(
        usage_writer(database.connect), lambda: USAGE_MACHINE, USAGE_CLUSTER, lambda: case.call(0)
    )
    context = MeivaContext(
        harness=Harness(case.harness),
        catalog=replace(model_catalog, usage_ledger=lambda: ledger),
        clock_factory=system_clock,
        usage_receipts=ScheduledUsageReceipt(submit, schedule),
        stage_external_usage=partial(stage_external_usage, aops_pool, case.incarnation),
    )
    turn = HarnessTurn(
        "turn-2",
        "finished",
        Usage(input_tokens=10, output_tokens=2),
        None,
        "success",
        False,
        False,
        session_id=PROVIDER_SESSION,
        generation=7,
    )
    await stage_turn_usage(context, case.agent, USAGE_MODEL, turn)
    assert db_conn.execute(
        "SELECT count(*) FROM agent_runtime_usage_receipts WHERE agent_id=%s",
        (case.agent,),
    ).fetchone() == (0,)
    assert len(spool.pending(after=0, limit=1)) == (0 if fenced else 1)
    assert ledger_count(db_conn, case.agent) == 0
