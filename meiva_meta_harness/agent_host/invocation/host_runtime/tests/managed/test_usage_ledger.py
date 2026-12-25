from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.clock.tests.fakes import clock_at
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_price_book
from base.lm.usage.reading import UsageReading
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.usage_ledger import (
    HostUsageLedgerService,
    query_usage_window,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.startup import (
    ProjectedCommit,
    catch_up_timeline,
    record_observations,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.provider.records.recorded_calls import (
    RecordedCall,
    RecordHome,
)
from meiva_meta_harness.agent_host.invocation.provider.records.usage_record import (
    HostUsageRow,
    price_recorded_call,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    external_evidence,
)
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
AGENT = UUID("0190a000-0000-7000-8000-000000000305")
SESSION = "0190a000-0000-7000-8000-000000009999"


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def build_node(home: Path) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    (home / str(AGENT)).mkdir(parents=True, exist_ok=True)
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    return writes


def inbox_key(writes: HostLocalWrites, text: str) -> str:
    inbound = InboundRequest(
        AGENT,
        OriginPrincipal(f"user:{CLUSTER}"),
        OperationKey(f"node-send-v2:{uuid4()}"),
        InboxKind.USER,
        text,
    )
    return writes.accept(inbound).receipt.inbox_operation_id


async def project(
    writes: HostLocalWrites,
    source: ExternalRecordSource,
    key: str,
    model: str,
) -> tuple[ProjectedCommit, ...]:
    scanned = scan_external_record(source, SESSION, (key,), now=NOW)
    assert len(scanned.turns) == 1 and not scanned.gaps
    profile = RecordProfile(source.harness, source.provider_home, source.workspace, model)
    committed = await record_observations(
        writes,
        clock_at(NOW),
        lambda _agent, _: profile,
        AGENT,
        scanned.turns,
        scanned.gaps,
    )
    assert not committed.gaps
    analyses = RecordAnalysisBatch(load_record_analysis)
    _ = await catch_up_timeline(
        writes,
        clock_at(NOW),
        AGENT,
        lambda turn, keys: external_evidence(
            profile, turn, None, analyses=analyses, input_keys=keys
        ),
        lambda: False,
        NOW,
    )
    books = RecordedCallBooks(writes, load_price_book(), booked_from=NOW - timedelta(days=1))
    await books.book(
        AGENT,
        RecordHome(source.harness, source.provider_home),
        (SESSION,),
        fallback_model=model,
        now=NOW,
    )
    return committed.turns


def _sample_window_rows(prices: PriceBook) -> list[HostUsageRow]:
    return [
        price_recorded_call(
            RecordedCall(
                "claude_code",
                "c-30m-sub",
                NOW - timedelta(minutes=30),
                "claude-sonnet-5-5",
                UsageReading(10_000, 1_000, 0, 8_000),
            ),
            fallback_model=None,
            now=NOW,
            prices=prices,
        ),
        HostUsageRow(
            call_id="c-3h-api",
            turn_inbox_id=2,
            occurred_at=NOW - timedelta(hours=3),
            billing_mode="api",
            model="gpt-6-sol",
            calls=1,
            tokens_in=5_000,
            tokens_out=500,
            tokens_reasoning=100,
            cache_read=2_500,
            cache_write_5m=0,
            cache_write_1h=0,
            cache_write_30m=0,
            cost_usd=0.0205,
        ),
        price_recorded_call(
            RecordedCall(
                "antigravity",
                "c-12h-unpriced-sub",
                NOW - timedelta(hours=12),
                "unknown-future-model",
                UsageReading(2_000, 200, 0, None),
            ),
            fallback_model=None,
            now=NOW,
            prices=prices,
        ),
        price_recorded_call(
            RecordedCall(
                "codex",
                "c-3d-sub",
                NOW - timedelta(days=3),
                "gpt-6-sol",
                UsageReading(4_000, 400, 50, 2_000),
            ),
            fallback_model=None,
            now=NOW,
            prices=prices,
        ),
        HostUsageRow(
            call_id="c-10d-api-unpriced",
            turn_inbox_id=5,
            occurred_at=NOW - timedelta(days=10),
            billing_mode="api",
            model="unpriced-api",
            calls=2,
            tokens_in=1_000,
            tokens_out=100,
            tokens_reasoning=0,
            cache_read=None,
            cache_write_5m=0,
            cache_write_1h=0,
            cache_write_30m=0,
            cost_usd=None,
        ),
    ]


def _assert_short_windows(conn: sqlite3.Connection) -> None:
    cost_1h, applied_1h = query_usage_window(conn, now=NOW, hours=1)
    assert (applied_1h, cost_1h.llm_calls, cost_1h.tokens_in, cost_1h.tokens_out) == (
        1,
        1,
        10_000,
        1_000,
    )
    assert cost_1h.cache_hit_pct == 80.0 and cost_1h.cost_usd_subscription > 0
    assert cost_1h.cost_usd_api == 0.0

    cost_6h, applied_6h = query_usage_window(conn, now=NOW, hours=6)
    assert (applied_6h, cost_6h.llm_calls, cost_6h.tokens_in, cost_6h.cache_hit_pct) == (
        6,
        2,
        15_000,
        70.0,
    )
    assert cost_6h.cost_usd_subscription > 0 and cost_6h.cost_usd_api > 0


def _assert_long_windows(conn: sqlite3.Connection) -> None:
    cost_24h, applied_24h = query_usage_window(conn, now=NOW, hours=24)
    assert (
        applied_24h,
        cost_24h.llm_calls,
        cost_24h.unpriced_calls_subscription,
        cost_24h.unpriced_calls_api,
    ) == (24, 3, 1, 0)

    cost_7d, applied_7d = query_usage_window(
        conn, now=NOW, hours=168, created_at=NOW - timedelta(hours=36)
    )
    assert (applied_7d, cost_7d.llm_calls, cost_7d.tokens_in) == (36, 4, 21_000)

    cost_all, applied_all = query_usage_window(conn, now=NOW, hours=None)
    assert (
        applied_all,
        cost_all.llm_calls,
        cost_all.unpriced_calls_subscription,
        cost_all.unpriced_calls_api,
    ) == (None, 6, 1, 2)


def test_sqlite_ledger_idempotent_upsert_and_window_rollups(tmp_path: Path) -> None:
    prices = load_price_book()
    rows = _sample_window_rows(prices)
    with closing(sqlite3.connect(tmp_path / "agent.db")) as conn:
        _ = conn.executescript(AGENT_DB.ddl)
        with conn:
            assert upsert_usage_rows(conn, rows) == 5
            assert upsert_usage_rows(conn, rows) == 0
        _assert_short_windows(conn)
        _assert_long_windows(conn)


def write_claude_fixture(tmp_path: Path, workspace: Path, input_key: str) -> tuple[Path, Path]:
    claude_home = tmp_path / "claude"
    claude_file = project_record_path(claude_home, workspace, SESSION)
    claude_file.parent.mkdir(parents=True, exist_ok=True)
    claude_lines = [
        {
            "type": "user",
            "uuid": key_uuid(input_key),
            "sessionId": SESSION,
            "isSidechain": False,
            "timestamp": (NOW - timedelta(minutes=40)).isoformat(),
            "message": {"role": "user", "content": "hi"},
        },
        {
            "type": "assistant",
            "uuid": "00000000-0000-4000-8000-000000000001",
            "sessionId": SESSION,
            "isSidechain": False,
            "timestamp": (NOW - timedelta(minutes=39)).isoformat(),
            "message": {
                "id": "msg_claude_1",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "thinking", "thinking": "hmm"}],
                "usage": {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 800,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 50,
                },
            },
        },
        {
            "type": "assistant",
            "uuid": "00000000-0000-4000-8000-000000000002",
            "sessionId": SESSION,
            "isSidechain": False,
            "timestamp": (NOW - timedelta(minutes=38)).isoformat(),
            "message": {
                "id": "msg_claude_1",
                "model": "claude-sonnet-5-5",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "done"}],
                "usage": {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 800,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 120,
                },
            },
        },
    ]
    claude_bytes = "".join(json.dumps(row) + "\n" for row in claude_lines).encode()
    _ = claude_file.write_bytes(claude_bytes)
    return claude_home, claude_file


def write_codex_fixture(
    tmp_path: Path,
    codex_input_key: str,
    *,
    codex_turn_id: str = "0190a000-0000-7000-8000-000000000077",
) -> tuple[Path, Path]:
    codex_home = (tmp_path / "codex").resolve()
    codex_file = (
        codex_home / "sessions" / "2026" / "12" / "15" / f"rollout-2026-12-15-{SESSION}.jsonl"
    )
    codex_file.parent.mkdir(parents=True, exist_ok=True)
    codex_lines = [
        {
            "type": "session_meta",
            "timestamp": (NOW - timedelta(minutes=30)).isoformat(),
            "ordinal": 0,
            "payload": {"id": SESSION},
        },
        {
            "type": "turn_context",
            "timestamp": (NOW - timedelta(minutes=30)).isoformat(),
            "ordinal": 1,
            "payload": {"model": "gpt-6-sol"},
        },
        {
            "type": "event_msg",
            "timestamp": (NOW - timedelta(minutes=30)).isoformat(),
            "ordinal": 2,
            "payload": {
                "type": "task_started",
                "turn_id": codex_turn_id,
                "root_turn_id": codex_turn_id,
                "turn_attribution": {
                    "turn_id": codex_turn_id,
                    "root_turn_id": codex_turn_id,
                    "parent_turn_id": None,
                    "turn_trigger": None,
                },
            },
        },
        {
            "type": "event_msg",
            "timestamp": (NOW - timedelta(minutes=30)).isoformat(),
            "ordinal": 3,
            "payload": {
                "type": "item_completed",
                "turn_id": codex_turn_id,
                "root_turn_id": codex_turn_id,
                "thread_id": SESSION,
                "started_at_ms": 1,
                "completed_at_ms": 2,
                "item": {
                    "type": "UserMessage",
                    "id": "u1",
                    "client_id": codex_input_key,
                    "content": [{"type": "text", "text": "go"}],
                },
            },
        },
        {
            "type": "token_usage_record",
            "timestamp": (NOW - timedelta(minutes=29)).isoformat(),
            "ordinal": 4,
            "payload": {
                "turn_id": codex_turn_id,
                "response_id": f"resp_{codex_turn_id}",
                "usage": {
                    "input_tokens": 4_000,
                    "cached_input_tokens": 2_000,
                    "output_tokens": 300,
                    "reasoning_output_tokens": 80,
                },
            },
        },
        {
            "type": "event_msg",
            "timestamp": (NOW - timedelta(minutes=28)).isoformat(),
            "ordinal": 5,
            "payload": {
                "type": "item_completed",
                "turn_id": codex_turn_id,
                "root_turn_id": codex_turn_id,
                "thread_id": SESSION,
                "started_at_ms": 2,
                "completed_at_ms": 3,
                "item": {
                    "type": "AgentMessage",
                    "id": "a1",
                    "phase": "final_answer",
                    "content": [{"type": "Text", "text": "ok"}],
                },
            },
        },
        {
            "type": "event_msg",
            "timestamp": (NOW - timedelta(minutes=28)).isoformat(),
            "ordinal": 6,
            "payload": {
                "type": "task_complete",
                "turn_id": codex_turn_id,
                "root_turn_id": codex_turn_id,
                "last_agent_message": "ok",
            },
        },
    ]
    codex_bytes = "".join(json.dumps(row) + "\n" for row in codex_lines).encode()
    _ = codex_file.write_bytes(codex_bytes)
    return codex_home, codex_file


def write_agy_fixture(tmp_path: Path, key: str) -> tuple[Path, Path]:
    agy_home = tmp_path / "agy"
    agy_file = transcript_paths(SESSION, home=agy_home)[0]
    agy_file.parent.mkdir(parents=True, exist_ok=True)
    agy_rows = [
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "step_index": 0,
            "content": "<USER_REQUEST>\nhello\n</USER_REQUEST>",
            "created_at": (NOW - timedelta(minutes=20)).isoformat(),
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "step_index": 1,
            "content": "step 1",
            "created_at": (NOW - timedelta(minutes=19)).isoformat(),
            "input_tokens": 500,
            "cache_read_tokens": 500,
            "output_tokens": 100,
            "model": "gemini-3.1-pro-preview",
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "step_index": 2,
            "content": "final",
            "created_at": (NOW - timedelta(minutes=18)).isoformat(),
        },
    ]
    encoded = [json.dumps(row).encode() + b"\n" for row in agy_rows]
    agy_bytes = b"".join(encoded)
    _ = agy_file.write_bytes(agy_bytes)
    ledger = inputs_path(agy_file)
    record_sent_input(
        ledger,
        key=key,
        min_offset=0,
        text_sha256=text_sha256("hello"),
        image_count=0,
    )
    record_bound_inputs(ledger, {0: BoundInput(key, 0, input_row_digest(agy_rows[0]))})
    return agy_home, agy_file


async def test_projections_commit_claude_codex_and_antigravity_call_usage(tmp_path: Path) -> None:
    writes = build_node(tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    claude_key = inbox_key(writes, "claude")
    codex_key = inbox_key(writes, "codex")
    agy_key = inbox_key(writes, "agy")
    claude_home, claude_file = write_claude_fixture(tmp_path, workspace, claude_key)
    codex_home, codex_file = write_codex_fixture(tmp_path, codex_key)
    agy_home, agy_file = write_agy_fixture(tmp_path, agy_key)

    for source, key, model in (
        (
            ExternalRecordSource("claude_code", claude_home, workspace),
            claude_key,
            "claude-sonnet-5-5",
        ),
        (ExternalRecordSource("codex", codex_home), codex_key, "gpt-6-sol"),
        (ExternalRecordSource("antigravity", agy_home), agy_key, "gemini-3.1-pro-preview"),
    ):
        assert await project(writes, source, key, model)
        assert not await project(writes, source, key, model)

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT count(*) FROM host_inbox WHERE operation_key = ?",
            (f"reply-visibility:{claude_key}",),
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT content FROM host_inbox WHERE operation_key = ?",
            (f"reply-visibility:{claude_key}",),
        ).fetchone() == (REPLY_VISIBILITY_RESEND,)

    service = HostUsageLedgerService(writes, now=lambda: NOW, lookup_alias=lambda _agent: 305)
    payload = service.query_activity(AGENT, hours=1)
    assert (payload.agent_id, payload.window_hours) == (305, 1)
    cost = payload.cost
    assert (cost.llm_calls, cost.tokens_in, cost.tokens_out, cost.cache_hit_pct) == (
        4,
        6_000,
        520,
        55.0,
    )
    assert cost.cost_usd_subscription > 0 and cost.cost_usd_api == 0.0
    assert cost.unpriced_calls_subscription >= 1

    claude_file.unlink()
    codex_file.unlink()
    agy_file.unlink()
    assert service.query_activity(AGENT, hours=1) == payload
