import asyncio
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import ChannelVersions, empty_checkpoint
from psycopg.rows import class_row
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from agent.ownership.tests.ownership_support import insert
from agent.runtime.native.seal import NATIVE_TIMELINE_TURN
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.history.transcript_timeline.record.harness import wire_id
from base.agents.runtime_events.model import TimelineConflictError
from base.api_contracts.usage import (
    ExternalUsageStage,
    ExternalUsageTurn,
    UsageEvidence,
    UsageEvidenceStatus,
    UsageLedgerEntry,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock.tests.fakes import system_clock
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.db.usage_ledger import read_usage_row, sealed_usage_writer, usage_writer
from base.lm.usage.receipt import encode_receipt
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.daemon import build_checkpointer
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    PreparedSource,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.timeline.native import NativeTimelineWriter
from services.agent_runner.agent_host.timeline.usage import stage_external_usage
from services.agent_runner.agent_host.timeline.usage_effects import (
    UsageEffect,
    UsageSettlement,
    reconcile_usage_effect,
)

USAGE_MACHINE = "runtime-usage-tests"
PROVIDER_SESSION = "01a1cefe-1b10-7702-84c6-59faba75cdf8"
USAGE_MODEL = "gemini-4-neon"
USAGE_CLUSTER = "usage-fixture"
_BODY = "private-transcript-body-canary"


@dataclass(frozen=True)
class UsageCase:
    incarnation: RuntimeIncarnation
    harness: str

    @property
    def agent(self) -> int:
        return self.incarnation.agent_id

    def call(self, index: int) -> str:
        if self.harness == "meiva":
            return f"api:provider:google:agent-{self.agent}-request-{index}"
        return f"harness:{self.harness}:{self.agent}:{PROVIDER_SESSION}:7:turn-2:{index}"


def usage_entry(case: UsageCase, index: int) -> UsageLedgerEntry:
    return UsageLedgerEntry(
        call_id=case.call(index),
        occurred_at=datetime(2026, 11, 30, tzinfo=UTC),
        agent_id=case.agent,
        machine=USAGE_MACHINE,
        cluster=USAGE_CLUSTER,
        source=None if case.harness == "meiva" else case.harness,
        billing="api" if case.harness == "meiva" else "subscription",
        usage_kind="agent",
        model=USAGE_MODEL,
        requested_model=USAGE_MODEL,
        provider="google",
        provider_request_id=f"agent-{case.agent}-request-{index}",
        calls=1,
        complete=True,
        tokens_in=850,
        tokens_out=13,
        tokens_reasoning=2,
        cache_read=640,
        cache_write_5m=None,
        cache_write_1h=None,
        cache_write_30m=None,
        cost_usd=Decimal("0.000352000001"),
        price_snapshot={"price_miss": 0.8, "price_out": 1.5},
        price_source="live",
    )


@pytest.fixture(params=["meiva", "codex", "claude_code", "antigravity"])
async def usage_case(
    request: pytest.FixtureRequest,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> UsageCase:
    return await create_usage_case(str(request.param), db_conn, aops_pool, database)


async def create_usage_case(
    harness: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> UsageCase:
    session = None if harness == "meiva" else PROVIDER_SESSION
    agent = create_agent(db_conn)
    _ = db_conn.execute(
        "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,'idling',%s,%s)",
        (agent, USAGE_MACHINE, harness),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,session_id,source_start,switched_by) "
        "VALUES (%s,0,%s,%s,0,'birth')",
        (agent, harness, session),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) VALUES (%s,0,%s,true)",
        (agent, uuid4()),
    )
    _ = insert(db_conn, agent)
    incarnation = await admit_hosted_runtime(aops_pool, agent, USAGE_MACHINE, uuid4(), db=database)
    assert incarnation is not None and incarnation.write_lease is not None
    return UsageCase(incarnation, harness)


async def seal_native_usage_fixture(
    pool: AsyncConnectionPool,
    case: UsageCase,
    *,
    recovery_pricing: str | None = None,
    metered: bool = False,
) -> str:
    owner = case.incarnation
    lease = owner.write_lease
    assert lease is not None
    messages = [
        AIMessage(
            id=f"answer-{index}",
            content=_BODY,
            usage_metadata={"input_tokens": 850, "output_tokens": 13, "total_tokens": 863}
            if metered and index == 0
            else None,
            additional_kwargs={
                "meiva_usage_evidence": {
                    "lease_id": str(lease.id),
                    "turn": 2,
                    "business_key": case.call(index),
                    "model": USAGE_MODEL,
                    "payload": encode_receipt(usage_entry(case, index)).decode() if index else None,
                    "pricing": recovery_pricing if not index else None,
                }
            },
        )
        for index in range(2)
    ]
    saver = await build_checkpointer(
        pool,
        checkpoint_interval=1,
        expected_owner=owner.owner,
        stage_timeline=NativeTimelineWriter(UserDeliveryMode.NAIVE, system_clock().now),
    )
    checkpoint = empty_checkpoint()
    versions: ChannelVersions = {"messages": "1"}
    checkpoint["channel_values"]["messages"] = messages
    checkpoint["channel_versions"].update(versions)
    _ = await saver.aput(
        bind_checkpoint_incarnation(
            {
                "configurable": {
                    "thread_id": str(case.agent),
                    "checkpoint_ns": "",
                    NATIVE_TIMELINE_TURN: 2,
                }
            },
            owner,
        ),
        checkpoint,
        {"source": "loop", "step": 0},
        versions,
    )
    return checkpoint["id"]


async def reduce_without_effects(
    _conn: psycopg.AsyncConnection, _source: PreparedSource, _fresh: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    return ()


async def test_external_usage_locator_wait_does_not_hold_the_owner_row(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database: Database
) -> None:
    case = await create_usage_case("claude_code", db_conn, aops_pool, database)
    pending = UsageEvidence(case.call(0), USAGE_MODEL, UsageEvidenceStatus.PENDING)
    outcome = ExternalUsageTurn(PROVIDER_SESSION, 7, "turn-2", (pending,), "turn:turn-2")
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        with db_conn.transaction():
            _ = db_conn.execute("LOCK agent_runtime_usage_receipts IN ACCESS EXCLUSIVE MODE")
            task = tasks.create_task(stage_external_usage(aops_pool, case.incarnation, outcome))
            while True:
                _ = db_conn.execute("SELECT pg_stat_clear_snapshot()")
                waiting = db_conn.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock' "
                    "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)) "
                    "AND query LIKE '%%SELECT record_key,pricing FROM agent_runtime_usage_receipts%%'"
                ).fetchone()
                if waiting is not None:
                    break
                await asyncio.sleep(0.01)
            assert not task.done()
            _ = db_conn.execute(
                "SELECT 1 FROM agents_meta WHERE id=%s FOR UPDATE NOWAIT", (case.agent,)
            )
        assert await task == ExternalUsageStage.STAGED


async def _external_seal(pool: AsyncConnectionPool, case: UsageCase, record: Path) -> UUID:
    selector, opening = provider_turn_open(case.harness, "turn-2")
    _ = record.write_text(json.dumps(opening) + "\n")
    spec = BindingSpec(uuid4(), case.agent, 0, PROVIDER_SESSION, case.harness, USAGE_MACHINE, 0, 7)
    source = SourceRegistration(
        "record", PROVIDER_SESSION, record, "v1", ZERO_CUT, ZERO_CUT, ZERO_CUT
    )
    store = RecordStore(pool)
    owner = case.incarnation
    assert await store.register(owner, spec, sources=(source,), writer_closed=True)
    evidence = (
        UsageEvidence(case.call(0), USAGE_MODEL, UsageEvidenceStatus.PENDING),
        UsageEvidence(case.call(1), USAGE_MODEL, UsageEvidenceStatus.PARTIAL, usage_entry(case, 1)),
    )
    assert (
        await stage_external_usage(
            pool, owner, ExternalUsageTurn(PROVIDER_SESSION, 7, "turn-2", evidence, selector)
        )
        is ExternalUsageStage.STAGED
    )
    scanner = RecordRecovery(
        store,
        budget=ReadBudget(max_bytes=4096, max_rows=8, max_prefix_bytes=4096),
        scan_limit=8,
        check_interval_s=0,
    )
    (prepared,) = await scanner.prepare(owner, USAGE_MACHINE)
    seal_id = uuid4()
    assert await store.seal(owner, prepared, seal_id, reduce=reduce_without_effects)
    assert not await store.seal(owner, prepared, seal_id, reduce=reduce_without_effects)
    return seal_id


def codex_usage_opening(turn: str, ordinal: int, *, parent: str | None = None) -> dict[str, object]:
    return {
        "type": "event_msg",
        "ordinal": ordinal,
        "timestamp": "2026-11-30T00:00:00Z",
        "payload": {
            "type": "task_started",
            "turn_id": turn,
            "turn_attribution": {"root_turn_id": parent or turn, "parent_turn_id": parent},
        },
    }


def provider_turn_open(harness: str, turn: str) -> tuple[str, dict[str, object]]:
    stamp = "2026-11-30T00:00:00Z"
    if harness == "codex":
        return f"turn:{turn}", {
            "type": "event_msg",
            "timestamp": stamp,
            "payload": {"type": "task_started", "turn_id": turn},
        }
    if harness == "claude_code":
        return f"input:{turn}", {
            "type": "user",
            "uuid": wire_id(harness, turn),
            "timestamp": stamp,
            "message": {"role": "user", "content": _BODY},
        }
    return f"input:{turn}", {
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": stamp,
        "content": f"<USER_REQUEST>\n<!-- meiva-input:{sha256(turn.encode()).hexdigest()} -->\n{_BODY}\n</USER_REQUEST>",
    }


class _ProcessExitedError(Exception):
    pass


async def test_seal_preserves_original_usage_and_ledger_commit_survives_lost_ack(
    usage_case: UsageCase,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    tmp_path: Path,
) -> None:
    case = usage_case
    await _assert_sealed_source(db_conn, aops_pool, case, tmp_path)
    first, second = usage_effects(db_conn, case.agent)
    receipts = db_conn.execute(
        "SELECT payload FROM agent_runtime_usage_receipts WHERE agent_id=%s AND payload IS NOT NULL",
        (case.agent,),
    ).fetchall()
    assert receipts == [(encode_receipt(usage_entry(case, 1)),)]
    assert _BODY not in repr(receipts)
    assert ledger_count(db_conn, case.agent) == 0

    read = partial(read_usage_row, database.connect)
    real_write = usage_writer(database.connect)
    settle = UsageSettlement(read, sealed_usage_writer(database.connect), USAGE_CLUSTER)
    if case.harness != "meiva":
        assert not await reconcile_usage_effect(aops_pool, settle, first)

    restarted = await _assert_commit_and_restart(aops_pool, db_conn, settle, second)

    original = usage_entry(case, 0)
    if case.harness == "meiva":
        assert real_write(original)
    else:
        evidence = UsageEvidence(
            first.business_key, USAGE_MODEL, UsageEvidenceStatus.FAULTED, original
        )
        assert (
            await stage_external_usage(
                aops_pool,
                case.incarnation,
                ExternalUsageTurn(PROVIDER_SESSION, 7, "turn-2", (evidence,)),
            )
            is ExternalUsageStage.STAGED
        )
        assert _cursor(db_conn, case.agent) == (2, 0)
    assert await reconcile_usage_effect(aops_pool, settle, first)
    assert await reconcile_usage_effect(aops_pool, restarted, first)
    _assert_settled_watermarks(db_conn, case, restarted, (first, second))


def _assert_settled_watermarks(
    db_conn: psycopg.Connection,
    case: UsageCase,
    restarted: UsageSettlement,
    effects: tuple[UsageEffect, UsageEffect],
) -> None:
    first, second = effects
    assert _cursor(db_conn, case.agent) == (2, 2)
    assert ledger_count(db_conn, case.agent) == 2
    assert restarted.read(first.business_key) == usage_entry(case, 0)
    assert restarted.read(second.business_key) == usage_entry(case, 1)
    if case.harness == "meiva":
        assert db_conn.execute(
            "SELECT last_no,contiguous_acked FROM agent_runtime_effect_cursors "
            "WHERE agent_id=%s AND kind='publication'",
            (case.agent,),
        ).fetchone() == (2, 0)


async def _assert_commit_and_restart(
    aops_pool: AsyncConnectionPool,
    db_conn: psycopg.Connection,
    settle: UsageSettlement,
    second: UsageEffect,
) -> UsageSettlement:
    def unexpected_read(call_id: str) -> UsageLedgerEntry | None:
        raise AssertionError(f"sealed receipt {call_id} must settle in its write transaction")

    def commit_then_exit(entry: UsageLedgerEntry) -> bool:
        assert settle.write(entry)
        raise _ProcessExitedError

    with pytest.raises(_ProcessExitedError):
        _ = await reconcile_usage_effect(
            aops_pool, UsageSettlement(unexpected_read, commit_then_exit, USAGE_CLUSTER), second
        )
    assert ledger_count(db_conn, second.agent_id) == 1
    assert _cursor(db_conn, second.agent_id) == (2, 0)

    def mismatched_price(booking: UsageLedgerEntry) -> bool:
        return settle.write(replace(booking, cost_usd=Decimal("0.0063")))

    conflicting = UsageSettlement(unexpected_read, mismatched_price, USAGE_CLUSTER)
    with pytest.raises(TimelineConflictError):
        _ = await reconcile_usage_effect(aops_pool, conflicting, second)
    assert _cursor(db_conn, second.agent_id) == (2, 0)

    restarted = UsageSettlement(unexpected_read, settle.write, USAGE_CLUSTER)
    assert await reconcile_usage_effect(aops_pool, restarted, second)
    return settle


async def _assert_sealed_source(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, case: UsageCase, tmp_path: Path
) -> None:
    if case.harness == "meiva":
        checkpoint = await seal_native_usage_fixture(aops_pool, case)
        assert db_conn.execute(
            "SELECT DISTINCT native_checkpoint_id FROM agent_runtime_usage_receipts WHERE agent_id=%s",
            (case.agent,),
        ).fetchall() == [(checkpoint,)]
    else:
        seal_id = await _external_seal(aops_pool, case, tmp_path / "parent.jsonl")
        assert db_conn.execute(
            "SELECT DISTINCT u.seal_id,u.generation FROM agent_runtime_usage_receipts u "
            "JOIN runtime_source_seals s USING(binding_id,seal_id) WHERE u.agent_id=%s",
            (case.agent,),
        ).fetchall() == [(seal_id, "7")]


def usage_effects(conn: psycopg.Connection, agent: int) -> list[UsageEffect]:
    with conn.cursor(row_factory=class_row(UsageEffect)) as cursor:
        _ = cursor.execute(
            "SELECT agent_id,effect_no,business_key,receipt_ref,receipt_digest "
            "FROM agent_runtime_effects WHERE agent_id=%s AND kind='usage' ORDER BY effect_no",
            (agent,),
        )
        return cursor.fetchall()


def _cursor(conn: psycopg.Connection, agent: int) -> tuple[object, ...] | None:
    row = conn.execute(
        "SELECT last_no,contiguous_acked FROM agent_runtime_effect_cursors "
        "WHERE agent_id=%s AND kind='usage'",
        (agent,),
    ).fetchone()
    conn.commit()
    return row


def ledger_count(conn: psycopg.Connection, agent: int) -> int:
    row = conn.execute(
        "SELECT count(*) FROM llm_usage_ledger WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert row is not None
    conn.commit()
    return int(row[0])
