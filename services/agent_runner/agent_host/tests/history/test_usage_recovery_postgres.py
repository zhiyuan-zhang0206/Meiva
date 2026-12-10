import json
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.runtime.external.harness_activity import TurnUsage, stage_turn_usage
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
from base.clock.tests.fakes import clock_at, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.db import Database
from base.db.usage_ledger import read_usage_row, sealed_usage_writer, usage_writer
from base.lm.catalog import CatalogBuilder, ModelCatalog
from base.lm.harness import TurnOrigin, TurnStarted, Usage
from base.lm.harness.engine import HarnessTurn
from base.lm.pricing.archive import load_archive
from base.lm.pricing.usage_snapshot import UsagePricing
from base.lm.usage.receipt import UsageReceiptStore
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from services.agent_runner.agent_host.scheduling.record_recovery.files import ZERO_CUT, ReadBudget
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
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
    reconcile_usage_page,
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


async def usage_scanner(
    pool: AsyncConnectionPool, case: UsageCase, path: Path, *, timers: ManualTimers | None = None
) -> RecordRecovery:
    binding = BindingSpec(
        uuid4(), case.agent, 0, PROVIDER_SESSION, case.harness, USAGE_MACHINE, 0, 7
    )
    source = SourceRegistration(
        "record", PROVIDER_SESSION, path, "v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
    )
    store = RecordStore(pool)
    assert await store.register(case.incarnation, binding, sources=(source,), writer_closed=True)
    return RecordRecovery(
        store, budget=ReadBudget(4096, 32, 4096), scan_limit=8, check_interval_s=0, timers=timers
    )


def record_lines(*rows: dict[str, object]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


async def stage_pending(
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
    _ = path.write_text(record_lines(first))
    scanner = await usage_scanner(aops_pool, case, path)
    (earlier,) = await scanner.prepare(case.incarnation, USAGE_MACHINE)
    _ = path.write_text(record_lines(first, second))
    await stage_pending(aops_pool, case, generation=generation)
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
    expected = (seal_id, len(record_lines(first).encode())) if generation == 7 else (None, None)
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
    _ = path.write_text(record_lines(opening))
    scanner = await usage_scanner(pool, case, path)
    await stage_pending(pool, case, pricing=pricing)
    (first,) = await scanner.prepare(case.incarnation, USAGE_MACHINE)
    assert await scanner.store.seal(case.incarnation, first, uuid4(), reduce=reduce_without_effects)
    with path.open("a") as stream:
        _ = stream.write(record_lines(*_terminal_rows(case.harness, metered=metered)))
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
                _ = stream.write(record_lines(later))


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
                sealed_usage_writer(checkpoint_pool.connection),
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


async def test_unreadable_checkpoint_ancestry_skips_its_effect_and_the_page_goes_on(
    aops_pool: AsyncConnectionPool,
    db_conn: psycopg.Connection,
    database: Database,
    model_catalog: ModelCatalog,
    caplog: pytest.LogCaptureFixture,
) -> None:
    case = await create_usage_case("meiva", db_conn, aops_pool, database)
    original = usage_entry(case, 0)
    ledger = UsageLedger(
        usage_writer(database.connect), lambda: USAGE_MACHINE, USAGE_CLUSTER, lambda: case.call(0)
    )
    pricing = UsagePricing.capture(
        USAGE_MODEL, model_catalog.prices, ledger, original.occurred_at, original.occurred_at
    )
    checkpoint = await seal_native_usage_fixture(
        aops_pool, case, recovery_pricing=pricing.encode(), metered=True
    )
    thread = str(case.agent)
    _ = db_conn.execute(
        "UPDATE checkpoints SET parent_checkpoint_id='archived-parent', "
        'metadata=metadata || \'{"counters_since_delta_snapshot": {"messages": [1, 0]}}\' '
        "WHERE thread_id=%s AND checkpoint_id=%s",
        (thread, checkpoint),
    )
    _ = db_conn.execute(
        "DELETE FROM checkpoint_blobs WHERE thread_id=%s AND channel='messages'", (thread,)
    )
    db_conn.commit()
    first, second = usage_effects(db_conn, case.agent)

    with database.pool(min_size=0, max_size=1, timeout=2, row_factory=dict_row) as checkpoint_pool:
        async with database.async_pool(
            AsyncConnectionPool, min_size=0, max_size=1, timeout=2
        ) as pool:
            consumer = UsageSettlement(
                partial(read_usage_row, database.connect),
                sealed_usage_writer(checkpoint_pool.connection),
                USAGE_CLUSTER,
                checkpoint=partial(read_checkpoint_usage, checkpoint_pool.connection),
            )
            for _ in range(2):
                assert await reconcile_usage_page(pool, USAGE_MACHINE, (0, 0), consumer) == (0, 0)

    states = dict(
        db_conn.execute(
            "SELECT effect_no,state FROM agent_runtime_effects WHERE agent_id=%s AND kind='usage'",
            (case.agent,),
        ).fetchall()
    )
    db_conn.commit()
    assert states == {first.effect_no: "pending", second.effect_no: "acked"}
    skipped = [r.getMessage() for r in caplog.records if "skipped this pass" in r.getMessage()]
    assert len(skipped) == 2
    assert all(f"effect {first.effect_no} " in m for m in skipped)
    assert all("delta messages ancestry is incomplete" in m for m in skipped)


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


@pytest.mark.parametrize("harness", ["codex", "antigravity", "claude_code"])
@pytest.mark.parametrize("lose_callback", [False, True], ids=["live", "restart"])
async def test_multistep_recovery_matches_terminal_callback(
    harness: str,
    lose_callback: bool,
    aops_pool: AsyncConnectionPool,
    db_conn: psycopg.Connection,
    database: Database,
    model_catalog: ModelCatalog,
    tmp_path: Path,
) -> None:
    case = await create_usage_case(harness, db_conn, aops_pool, database)
    path = tmp_path / "parent.jsonl"
    _, opening = provider_turn_open(harness, "turn-2")
    _ = path.write_text(record_lines(opening))
    scanner = await usage_scanner(aops_pool, case, path)
    ledger = UsageLedger(
        usage_writer(database.connect),
        lambda: USAGE_MACHINE,
        USAGE_CLUSTER,
        lambda: uuid4().hex,
    )
    original = usage_entry(case, 0)
    now = original.occurred_at
    ctx = MeivaContext(
        harness=Harness(harness),
        catalog=replace(model_catalog, usage_ledger=lambda: ledger),
        clock_factory=lambda: clock_at(now),
        stage_external_usage=partial(stage_external_usage, aops_pool, case.incarnation),
    )
    usage = TurnUsage(ctx, case.agent, lambda: USAGE_MODEL, lambda: PROVIDER_SESSION)
    await usage.opened(
        TurnStarted(
            "turn-2",
            TurnOrigin.INPUT,
            ("turn-2",),
            7,
            provider_turn_id="turn-2" if harness == "codex" else None,
        )
    )
    (first,) = await scanner.prepare(case.incarnation, USAGE_MACHINE)
    assert await scanner.store.seal(case.incarnation, first, uuid4(), reduce=reduce_without_effects)

    with path.open("a") as stream:
        _ = stream.write(record_lines(*multistep_rows(harness)))

    steps = (Usage(201, 17), Usage(850, 13))
    aggregate = sum(steps, Usage())
    claude = harness == "claude_code"
    units = ((aggregate, 2),) if claude else tuple((step, 1) for step in steps)
    now += timedelta(minutes=1)
    if not lose_callback:
        await usage.finished(
            HarnessTurn(
                "turn-2",
                "done",
                aggregate,
                None,
                "success",
                False,
                False,
                num_turns=2,
                steps=() if claude else steps,
                session_id=PROVIDER_SESSION,
                generation=7,
            )
        )

    (second,) = await scanner.prepare(case.incarnation, USAGE_MACHINE)
    assert await scanner.store.seal(
        case.incarnation, second, uuid4(), reduce=reduce_without_effects
    )
    await settle_after_restart(
        case,
        aops_pool,
        db_conn,
        database,
        before_recovery=1 if lose_callback else len(units),
    )
    _assert_multistep_ledger(case, db_conn, database, ledger, model_catalog, units)


async def settle_after_restart(
    case: UsageCase,
    aops_pool: AsyncConnectionPool,
    db_conn: psycopg.Connection,
    database: Database,
    *,
    before_recovery: int,
) -> None:
    assert ledger_count(db_conn, case.agent) == 0
    successor = await admit_hosted_runtime(
        aops_pool, case.agent, USAGE_MACHINE, uuid4(), db=database
    )
    assert successor is not None and successor.write_lease != case.incarnation.write_lease

    read = partial(read_usage_row, database.connect)
    settle = UsageSettlement(read, sealed_usage_writer(database.connect), USAGE_CLUSTER)
    async with database.async_pool(AsyncConnectionPool, min_size=0, max_size=1, timeout=2) as pool:
        initial = usage_effects(db_conn, case.agent)
        assert len(initial) == before_recovery
        assert await reconcile_usage_effect(pool, settle, initial[0])
        db_conn.commit()
        for effect in usage_effects(db_conn, case.agent):
            assert await reconcile_usage_effect(pool, settle, effect)
            assert await reconcile_usage_effect(pool, settle, effect)


def _assert_multistep_ledger(
    case: UsageCase,
    db_conn: psycopg.Connection,
    database: Database,
    ledger: UsageLedger,
    model_catalog: ModelCatalog,
    units: tuple[tuple[Usage, int], ...],
) -> None:
    original = usage_entry(case, 0)
    assert ledger_count(db_conn, case.agent) == len(units)
    price = UsagePricing.capture(
        USAGE_MODEL, model_catalog.prices, ledger, original.occurred_at, original.occurred_at
    )
    for index, (step, calls) in enumerate(units):
        expected = price.apply(
            replace(
                usage_entry(case, index),
                requested_model=None,
                provider=None,
                provider_request_id=None,
                calls=calls,
                tokens_reasoning=0,
                cache_read=None,
                tokens_in=step.input_tokens,
                tokens_out=step.output_tokens,
            )
        )
        assert read_usage_row(database.connect, case.call(index)) == expected
    assert db_conn.execute(
        "SELECT last_no,contiguous_acked FROM agent_runtime_effect_cursors "
        "WHERE agent_id=%s AND kind='usage'",
        (case.agent,),
    ).fetchone() == (len(units), len(units))


def multistep_rows(harness: str) -> tuple[dict[str, object], ...]:
    terminal = _terminal_rows(harness, metered=True)
    first_step: dict[str, object]
    if harness == "codex":
        first_step = {
            **terminal[0],
            "payload": {
                "turn_id": "turn-2",
                "response_id": "earlier-model-call",
                "usage": {"input_tokens": 201, "output_tokens": 17},
            },
        }
    elif harness == "claude_code":
        first_step = {
            **terminal[0],
            "uuid": "earlier-reply",
            "message": {
                "role": "assistant",
                "model": USAGE_MODEL,
                "content": [{"type": "text", "text": "calling tool"}],
                "id": "earlier-model-call",
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 201, "output_tokens": 17},
            },
        }
    else:
        first_step = {
            **terminal[0],
            "input_tokens": 201,
            "output_tokens": 17,
            "tool_calls": [{"name": "document_lookup", "args": {}}],
        }
    return (first_step, *terminal)


@pytest.mark.parametrize(
    "rewrites",
    [
        pytest.param((), id="append"),
        pytest.param(("rewritte",), id="same-length"),
        pytest.param(("a longer prelude",), id="grown"),
        pytest.param(("a longer prelude", "an even longer second prelude"), id="grown-twice"),
    ],
)
@pytest.mark.parametrize(
    "variant",
    [
        "control",
        "replayed-step",
        "enriched-step",
        "replayed-opening",
        "next-opening",
        "identityless-step",
        "replayed-stale-sample",
        "terminal-revision",
    ],
)
async def test_antigravity_usage_recovers_each_model_call_once(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    model_catalog: ModelCatalog,
    tmp_path: Path,
    loguru_records: LogRecords,
    rewrites: tuple[str, ...],
    variant: str,
) -> None:
    case = await create_usage_case("antigravity", db_conn, aops_pool, database)
    path = tmp_path / "parent.jsonl"
    _, opening = provider_turn_open("antigravity", "turn-2")
    step, final = multistep_rows("antigravity")
    prelude: dict[str, object] = {"type": "GENERIC", "step_index": 0, "content": "original"}
    opening, step, final = (
        {**row, "step_index": index} for index, row in enumerate((opening, step, final), 1)
    )
    original_step, tail = _antigravity_usage_rows(variant, opening, step, final)
    _ = path.write_text(record_lines(prelude, opening, original_step))
    scanner = await usage_scanner(aops_pool, case, path)
    ledger = UsageLedger(
        usage_writer(database.connect), lambda: USAGE_MACHINE, USAGE_CLUSTER, lambda: uuid4().hex
    )
    now = usage_entry(case, 0).occurred_at
    pricing = UsagePricing.capture(USAGE_MODEL, model_catalog.prices, ledger, now, now).encode()
    await stage_pending(aops_pool, case, pricing=pricing)
    recovery = OwnerRecordRecovery(scanner, reduce_without_effects, uuid4)
    await recovery.recover(case.incarnation, USAGE_MACHINE)
    # meiva:link docs/history/2026-12-11/antigravity-recovered-usage-idempotency.md
    append_tail = not rewrites or variant == "identityless-step"
    for index, content in enumerate(rewrites, 1):
        prelude["content"] = content
        sealed_tail = tail if index == len(rewrites) and not append_tail else ()
        _ = path.write_text(record_lines(prelude, opening, original_step, *sealed_tail))
        await recovery.recover(case.incarnation, USAGE_MACHINE)
    if append_tail:
        with path.open("a") as stream:
            _ = stream.write(record_lines(*tail))
        await recovery.recover(case.incarnation, USAGE_MACHINE)
    assert db_conn.execute(
        "SELECT record_start FROM agent_runtime_usage_receipts WHERE agent_id=%s",
        (case.agent,),
    ).fetchone() == (len(record_lines(prelude).encode()),)
    assert db_conn.execute(
        "SELECT count(*) FROM audit_events WHERE agent_id=%s AND event_name='record_recovery_reanchored'",
        (case.agent,),
    ).fetchone() == (len(rewrites),)
    db_conn.commit()
    await settle_after_restart(case, aops_pool, db_conn, database, before_recovery=1)
    expected = {
        "next-opening": [(201, 17, None)],
        "replayed-stale-sample": [(302, 21, 2), (850, 13, None)],
        "terminal-revision": [(201, 17, None), (851, 14, None)],
    }.get(variant, [(201, 17, None), (850, 13, None)])
    assert db_conn.execute(
        "SELECT call_id,tokens_in,tokens_out,cache_read FROM llm_usage_ledger "
        "WHERE agent_id=%s ORDER BY call_id",
        (case.agent,),
    ).fetchall() == [(case.call(index), *tokens) for index, tokens in enumerate(expected)]
    assert db_conn.execute(
        "SELECT business_key,status FROM agent_runtime_usage_receipts "
        "WHERE agent_id=%s ORDER BY business_key",
        (case.agent,),
    ).fetchall() == [(case.call(index), "complete") for index in range(len(expected))]
    audits = loguru_records.extras(event="runtime_usage_identityless_planner")
    assert [(audit["agent_id"], audit["count"]) for audit in audits] == (
        [(case.agent, 1)] if variant == "identityless-step" else []
    )


def _antigravity_usage_rows(
    variant: str,
    opening: dict[str, object],
    step: dict[str, object],
    final: dict[str, object],
) -> tuple[dict[str, object], tuple[dict[str, object], ...]]:
    if variant == "identityless-step":
        step = {key: value for key, value in step.items() if key != "step_index"}
    if variant in ("replayed-step", "identityless-step"):
        return step, (step, final)
    if variant == "enriched-step":
        incomplete = {
            key: value
            for key, value in step.items()
            if key not in ("input_tokens", "output_tokens")
        }
        return incomplete, (step, final)
    if variant == "replayed-opening":
        return step, (opening, final)
    if variant == "next-opening":
        _, next_opening = provider_turn_open("antigravity", "turn-3")
        return step, ({**next_opening, "step_index": 3}, {**final, "step_index": 4})
    if variant == "replayed-stale-sample":
        revised = {**step, "input_tokens": 300, "output_tokens": 21, "cache_read_tokens": 2}
        without_cache = {**step, "input_tokens": 999}
        return step, (revised, step, without_cache, final)
    if variant == "terminal-revision":
        return step, (final, {**final, "input_tokens": 851, "output_tokens": 14})
    assert variant == "control"
    return step, (final,)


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
