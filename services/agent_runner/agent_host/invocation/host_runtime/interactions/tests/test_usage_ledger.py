from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    OPERATOR,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AgentSummaryInput,
    TurnActivityHourlyInput,
    apply_peer_sync_batch,
    ensure_host_db,
    format_utc_us,
    host_db_connection,
    hour_utc_str,
    read_outbox_since,
    upsert_local_agent_summary,
    upsert_local_turn_activity_hour,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.activity import (
    HostUsageSync,
    LocalHostActivity,
    prepare_host_usage_db,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.usage_ledger import (
    HostUsageLedgerService,
    query_usage_window,
)
from services.agent_runner.agent_host.invocation.host_turn_facts import start_turn_timing
from services.agent_runner.agent_host.invocation.host_turn_store import (
    ensure_turn_schema,
    set_running,
    settle_turn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import AgyHostRecord
from services.agent_runner.agent_host.invocation.provider.claude_record import ClaudeHostRecord
from services.agent_runner.agent_host.invocation.provider.codex_record import CodexHostRecord
from services.agent_runner.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    price_usage_row,
)
from services.agent_runner.agent_host.invocation.settlement.usage_rows import upsert_usage_rows

_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_SESSION = "0190a000-0000-7000-8000-000000009999"


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _build_node(home: Path) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    membership = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS[OPERATOR]), verify_document(membership).revision.digest
    )
    node = HostLocalNode(home, home / "node.db", log, "mini", False, 2, Lock())
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    writes.append_membership(membership)
    (home / str(_AGENT)).mkdir(parents=True, exist_ok=True)
    origin = signed_link(
        index=0,
        host="mini",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=_AGENT,
    )
    writes.activate(_AGENT, (origin,))
    record_local(writes.node.node_database, writes.node.local_node, _AGENT)
    return writes


def _commit_settled_turn(
    writes: HostLocalWrites,
    *,
    op_key: str,
    result: HostTurnResult,
    started_at: datetime,
) -> int:
    principal = OriginPrincipal(f"operator:{CLUSTER}")
    inbound = InboundRequest(
        _AGENT, 0, principal, OperationKey(f"node-send-v2:{uuid4()}"), "chat", op_key, None
    )
    accepted = writes.accept(inbound)
    with writes.local_turn_transaction(_AGENT, write=True) as (conn, _):
        ensure_turn_schema(conn)
        fact = read_inbound_fact(conn, _AGENT, accepted.receipt.inbox_id)
        assert fact is not None
        running = set_running(conn, fact, generation=0)
        start_turn_timing(conn, running.inbox_id, started_at)
        terminal = running.__class__(
            running.inbox_id,
            running.inbox_operation_id,
            running.receipt_digest,
            running.generation,
            HostTurnStatus.COMPLETED,
            result=result,
        )
        _ = settle_turn(conn, running, terminal)
    return accepted.receipt.inbox_id


def _sample_window_rows(prices: PriceBook) -> list[HostUsageRow]:
    return [
        price_usage_row(
            call_id="c-30m-sub",
            turn_inbox_id=1,
            occurred_at=_NOW - timedelta(minutes=30),
            source="claude_code",
            raw_model="claude-sonnet-5-5",
            calls=1,
            tokens_in=10_000,
            tokens_out=1_000,
            tokens_reasoning=0,
            cache_read=8_000,
            cache_write_5m=0,
            cache_write_1h=0,
            cache_write_30m=0,
            prices=prices,
        ),
        price_usage_row(
            call_id="c-3h-api",
            turn_inbox_id=2,
            occurred_at=_NOW - timedelta(hours=3),
            source="meiva",
            raw_model="gpt-6-sol",
            calls=1,
            tokens_in=5_000,
            tokens_out=500,
            tokens_reasoning=100,
            cache_read=2_500,
            cache_write_5m=0,
            cache_write_1h=0,
            cache_write_30m=0,
            prices=prices,
        ),
        price_usage_row(
            call_id="c-12h-unpriced-sub",
            turn_inbox_id=3,
            occurred_at=_NOW - timedelta(hours=12),
            source="antigravity",
            raw_model="unknown-future-model",
            calls=1,
            tokens_in=2_000,
            tokens_out=200,
            tokens_reasoning=0,
            cache_read=None,
            cache_write_5m=0,
            cache_write_1h=0,
            cache_write_30m=0,
            prices=prices,
        ),
        price_usage_row(
            call_id="c-3d-sub",
            turn_inbox_id=4,
            occurred_at=_NOW - timedelta(days=3),
            source="codex",
            raw_model="gpt-6-sol",
            calls=1,
            tokens_in=4_000,
            tokens_out=400,
            tokens_reasoning=50,
            cache_read=2_000,
            cache_write_5m=0,
            cache_write_1h=0,
            cache_write_30m=0,
            prices=prices,
        ),
        HostUsageRow(
            call_id="c-10d-api-unpriced",
            turn_inbox_id=5,
            occurred_at=_NOW - timedelta(days=10),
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
            priced=False,
        ),
    ]


def _assert_short_windows(conn: sqlite3.Connection) -> None:
    cost_1h, applied_1h = query_usage_window(conn, now=_NOW, hours=1)
    assert (applied_1h, cost_1h.llm_calls, cost_1h.tokens_in, cost_1h.tokens_out) == (
        1,
        1,
        10_000,
        1_000,
    )
    assert cost_1h.cache_hit_pct == 80.0 and cost_1h.cost_usd_subscription > 0
    assert cost_1h.cost_usd_api == 0.0

    cost_6h, applied_6h = query_usage_window(conn, now=_NOW, hours=6)
    assert (applied_6h, cost_6h.llm_calls, cost_6h.tokens_in, cost_6h.cache_hit_pct) == (
        6,
        2,
        15_000,
        70.0,
    )
    assert cost_6h.cost_usd_subscription > 0 and cost_6h.cost_usd_api > 0


def _assert_long_windows(conn: sqlite3.Connection) -> None:
    cost_24h, applied_24h = query_usage_window(conn, now=_NOW, hours=24)
    assert (
        applied_24h,
        cost_24h.llm_calls,
        cost_24h.unpriced_calls_subscription,
        cost_24h.unpriced_calls_api,
    ) == (24, 3, 1, 0)

    cost_7d, applied_7d = query_usage_window(
        conn, now=_NOW, hours=168, created_at=_NOW - timedelta(hours=36)
    )
    assert (applied_7d, cost_7d.llm_calls, cost_7d.tokens_in) == (36, 4, 21_000)

    cost_all, applied_all = query_usage_window(conn, now=_NOW, hours=None)
    assert (
        applied_all,
        cost_all.llm_calls,
        cost_all.unpriced_calls_subscription,
        cost_all.unpriced_calls_api,
    ) == (None, 6, 1, 2)


def test_sqlite_ledger_idempotent_upsert_and_window_rollups(tmp_path: Path) -> None:
    prices = PriceBook(load_archive(), {})
    rows = _sample_window_rows(prices)
    with closing(sqlite3.connect(tmp_path / "agent.db")) as conn:
        with conn:
            assert upsert_usage_rows(conn, rows) == 5
            assert upsert_usage_rows(conn, rows) == 0
        _assert_short_windows(conn)
        _assert_long_windows(conn)


def _write_claude_fixture(tmp_path: Path, workspace: Path) -> tuple[Path, Path, HostTurnResult]:
    claude_home = tmp_path / "claude"
    claude_file = project_record_path(claude_home, workspace, _SESSION)
    claude_file.parent.mkdir(parents=True, exist_ok=True)
    input_key = "a" * 64
    claude_lines = [
        {
            "type": "user",
            "uuid": key_uuid(input_key),
            "sessionId": _SESSION,
            "isSidechain": False,
            "timestamp": (_NOW - timedelta(minutes=40)).isoformat(),
            "message": {"role": "user", "content": "hi"},
        },
        {
            "type": "assistant",
            "uuid": "00000000-0000-4000-8000-000000000001",
            "sessionId": _SESSION,
            "isSidechain": False,
            "timestamp": (_NOW - timedelta(minutes=39)).isoformat(),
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
            "sessionId": _SESSION,
            "isSidechain": False,
            "timestamp": (_NOW - timedelta(minutes=38)).isoformat(),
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
    claude_ev = ClaudeHostRecord(
        session_id=_SESSION,
        turn_id=key_uuid(input_key),
        stop_id="00000000-0000-4000-8000-000000000002",
        start=0,
        end=len(claude_bytes),
        digest=sha256(claude_bytes).hexdigest(),
    )
    return (
        claude_home,
        claude_file,
        HostTurnResult(
            harness="claude_code",
            session_id=_SESSION,
            provider_turn_id=claude_ev.turn_id,
            evidence_ref=claude_ev.model_dump_json(),
        ),
    )


def _write_codex_fixture(tmp_path: Path) -> tuple[Path, Path, HostTurnResult]:
    codex_home = (tmp_path / "codex").resolve()
    codex_file = (
        codex_home / "sessions" / "2026" / "12" / "15" / f"rollout-2026-12-15-{_SESSION}.jsonl"
    )
    codex_file.parent.mkdir(parents=True, exist_ok=True)
    codex_turn_id = "0190a000-0000-7000-8000-000000000077"
    codex_input_key = "b" * 64
    codex_lines = [
        {
            "type": "session_meta",
            "timestamp": (_NOW - timedelta(minutes=30)).isoformat(),
            "ordinal": 0,
            "payload": {"id": _SESSION},
        },
        {
            "type": "turn_context",
            "timestamp": (_NOW - timedelta(minutes=30)).isoformat(),
            "ordinal": 1,
            "payload": {"model": "gpt-6-sol"},
        },
        {
            "type": "event_msg",
            "timestamp": (_NOW - timedelta(minutes=30)).isoformat(),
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
            "timestamp": (_NOW - timedelta(minutes=30)).isoformat(),
            "ordinal": 3,
            "payload": {
                "type": "item_completed",
                "turn_id": codex_turn_id,
                "root_turn_id": codex_turn_id,
                "thread_id": _SESSION,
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
            "timestamp": (_NOW - timedelta(minutes=29)).isoformat(),
            "ordinal": 4,
            "payload": {
                "turn_id": codex_turn_id,
                "response_id": "resp_codex_1",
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
            "timestamp": (_NOW - timedelta(minutes=28)).isoformat(),
            "ordinal": 5,
            "payload": {
                "type": "item_completed",
                "turn_id": codex_turn_id,
                "root_turn_id": codex_turn_id,
                "thread_id": _SESSION,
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
            "timestamp": (_NOW - timedelta(minutes=28)).isoformat(),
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
    codex_ev = CodexHostRecord(
        session_id=_SESSION,
        turn_id=codex_turn_id,
        input_key=codex_input_key,
        start=0,
        end=len(codex_bytes),
        digest=sha256(codex_bytes).hexdigest(),
    )
    return (
        codex_home,
        codex_file,
        HostTurnResult(
            harness="codex",
            session_id=_SESSION,
            provider_turn_id=codex_turn_id,
            evidence_ref=codex_ev.model_dump_json(),
        ),
    )


def _write_agy_fixture(tmp_path: Path) -> tuple[Path, Path, HostTurnResult]:
    agy_home = tmp_path / "agy"
    agy_file = (
        agy_home
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / _SESSION
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    agy_file.parent.mkdir(parents=True, exist_ok=True)
    agy_rows = [
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "step_index": 0,
            "content": "hello",
            "created_at": (_NOW - timedelta(minutes=20)).isoformat(),
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "step_index": 1,
            "content": "step 1",
            "created_at": (_NOW - timedelta(minutes=19)).isoformat(),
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
            "created_at": (_NOW - timedelta(minutes=18)).isoformat(),
        },
    ]
    encoded = [json.dumps(row).encode() + b"\n" for row in agy_rows]
    agy_bytes = b"".join(encoded)
    _ = agy_file.write_bytes(agy_bytes)
    assert transcript_path(_SESSION, home=agy_home) == agy_file
    planner_1_offset = len(encoded[0])
    planner_2_offset = len(encoded[0]) + len(encoded[1])
    agy_ev = AgyHostRecord(
        version=2,
        session_id=_SESSION,
        turn_id=f"agy:{planner_2_offset}",
        start=0,
        end=len(agy_bytes),
        digest=sha256(agy_bytes).hexdigest(),
        planner_offsets=(planner_1_offset, planner_2_offset),
        stop_reason="end_turn",
    )
    return (
        agy_home,
        agy_file,
        HostTurnResult(
            harness="antigravity",
            session_id=_SESSION,
            provider_turn_id=agy_ev.turn_id,
            evidence_ref=agy_ev.model_dump_json(),
        ),
    )


def test_lazy_backfill_extracts_claude_codex_and_antigravity_transcripts(tmp_path: Path) -> None:
    writes = _build_node(tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    claude_home, claude_file, claude_result = _write_claude_fixture(tmp_path, workspace)
    codex_home, codex_file, codex_result = _write_codex_fixture(tmp_path)
    agy_home, agy_file, agy_result = _write_agy_fixture(tmp_path)

    _ = _commit_settled_turn(
        writes,
        op_key="claude-turn-1",
        result=claude_result,
        started_at=_NOW - timedelta(minutes=40),
    )
    _ = _commit_settled_turn(
        writes, op_key="codex-turn-1", result=codex_result, started_at=_NOW - timedelta(minutes=30)
    )
    _ = _commit_settled_turn(
        writes, op_key="agy-turn-1", result=agy_result, started_at=_NOW - timedelta(minutes=20)
    )

    homes = {
        "claude_code": (claude_home, workspace, "claude-sonnet-5-5"),
        "codex": (codex_home, workspace, "gpt-6-sol"),
        "antigravity": (agy_home, workspace, "gemini-3.1-pro-preview"),
    }
    service = HostUsageLedgerService(
        writes=writes,
        now=lambda: _NOW,
        resolve_harness=lambda _agent, h: homes.get(h),
        lookup_alias=lambda _agent: 405,
    )

    payload = service.query_activity(_AGENT, hours=1)
    assert (payload["agent"], payload["agent_id"], payload["window_hours"]) == (str(_AGENT), 405, 1)
    cost = payload["cost"]
    assert isinstance(cost, dict)
    assert (cost["llm_calls"], cost["tokens_in"], cost["tokens_out"], cost["cache_hit_pct"]) == (
        4,
        6_000,
        520,
        55.0,
    )
    assert cost["cost_usd_subscription"] > 0 and cost["cost_usd_api"] == 0.0
    assert cost["unpriced_calls_subscription"] >= 1

    claude_file.unlink()
    codex_file.unlink()
    agy_file.unlink()
    assert service.query_activity(_AGENT, hours=1) == payload


def test_activity_snapshot_merges_local_turns_and_host_db_cluster_usage(tmp_path: Path) -> None:
    writes = _build_node(tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    claude_home, _, claude_result = _write_claude_fixture(tmp_path, workspace)
    _ = _commit_settled_turn(
        writes,
        op_key="claude-sync-1",
        result=claude_result,
        started_at=_NOW - timedelta(minutes=20),
    )

    host_db = prepare_host_usage_db(
        tmp_path / "home", local_node="mini", uid=0, now=_NOW, darwin=False
    )
    activity = LocalHostActivity(
        tmp_path / "home" / "turn-activity.sqlite3",
        "mini",
        False,
        lambda: _NOW,
        host_db=host_db,
    )
    activity.initialize()
    activity.record(
        _AGENT,
        HostTurnRecord(1, "op-1", "d", 0, HostTurnStatus.RUNNING, None, None, None),
    )
    activity.record(
        _AGENT,
        HostTurnRecord(1, "op-1", "d", 0, HostTurnStatus.COMPLETED, claude_result, 1, None),
    )

    homes = {"claude_code": (claude_home, workspace, "claude-sonnet-5-5")}
    usage_sync = HostUsageSync(
        writes=writes,
        host_db=host_db,
        local_node="mini",
        now=lambda: _NOW,
        prices=PriceBook(archive=load_archive(), plugin={}),
        list_agents=lambda: (_AGENT,),
        darwin=False,
    )
    service = HostUsageLedgerService(
        writes=writes,
        now=lambda: _NOW,
        resolve_harness=lambda _agent, h: homes.get(h),
        lookup_alias=lambda _agent: 405,
        on_rows_indexed=usage_sync.on_rows_indexed,
    )
    _ = service.query_activity(_AGENT, hours=1)

    peer_hour = hour_utc_str(_NOW - timedelta(minutes=10))
    now_str = format_utc_us(_NOW)
    db_air = ensure_host_db(tmp_path / "air" / "state")
    with host_db_connection(db_air) as conn_air:
        _ = upsert_local_turn_activity_hour(
            conn_air,
            TurnActivityHourlyInput(
                host="air",
                hour_utc=peer_hour,
                agent_ids=("0190a000-0000-7000-8000-000000000501",),
                started_count=2,
                completed_count=2,
                failed_count=0,
                reconciliation_required_count=0,
                updated_at=now_str,
            ),
        )
        _ = upsert_local_agent_summary(
            conn_air,
            AgentSummaryInput(
                agent_id=501,
                agent_uuid="0190a000-0000-7000-8000-000000000501",
                host="air",
                status="running",
                updated_at=now_str,
            ),
        )
        air_events, air_head = read_outbox_since(conn_air, since_seq=0)

    with host_db_connection(host_db) as conn:
        _ = apply_peer_sync_batch(
            conn, peer_host="air", events=air_events, latest_seq=air_head, observed_at=now_str
        )

    snap = activity.snapshot(1, running=1)
    assert snap.running == 2
    assert snap.activity is not None
    assert (snap.activity.agents, snap.activity.started, snap.activity.completed) == (2, 3, 3)
    assert snap.tokens is not None and snap.tokens.input > 0
    assert snap.subscription_cost_usd is not None and snap.subscription_cost_usd > 0
    assert snap.cost_usd == 0.0


async def test_local_host_activity_tracks_and_summarizes_attention(tmp_path: Path) -> None:
    now = _NOW
    host_db = prepare_host_usage_db(
        tmp_path / "home", local_node="mini", uid=0, now=now, darwin=False
    )
    seq = iter(("span-1", "span-2", "span-3"))
    activity = LocalHostActivity(
        tmp_path / "home" / "turn-activity.sqlite3",
        "mini",
        False,
        lambda: now,
        host_db=host_db,
        mint_span_id=lambda: next(seq),
    )
    activity.initialize()

    status, _, _ = await activity.record_focus(b'{"client_id":"tab-a","agent_id":405}')
    assert status == 202
    now += timedelta(seconds=20)
    activity.record_user_send(405, now - timedelta(seconds=5), operation_key="op-send-1")
    activity.record_user_send(405, now - timedelta(seconds=5), operation_key="op-send-1")
    status, _, _ = await activity.record_focus(b'{"client_id":"tab-a","agent_id":406}')
    assert status == 202
    now += timedelta(minutes=2)
    status, _, _ = await activity.record_focus(b'{"client_id":"tab-a","agent_id":null}')
    assert status == 202

    bad_status, _, _ = await activity.record_focus(b'{"client_id":"","agent_id":0}')
    assert bad_status == 400

    snap = activity.snapshot(1, running=0)
    assert snap.attention is not None
    assert (
        snap.attention.switches,
        snap.attention.looks,
        snap.attention.glances,
        snap.attention.looks_without_message,
        snap.attention.messages,
    ) == (1, 2, 1, 1, 1)
    assert snap.attention.focused_seconds == 140.0
    assert snap.attention.mean_look_seconds == 70.0
    assert snap.attention.quiet_seconds is None

    tz_activity = LocalHostActivity(
        tmp_path / "home" / "turn-activity.sqlite3",
        "mini",
        False,
        lambda: now,
        host_db=host_db,
        system_timezone="America/Los_Angeles",
    )
    tz_activity.initialize()
    tz_snap = tz_activity.snapshot(1, running=0)
    assert tz_snap.attention is not None
    assert tz_snap.attention.quiet_seconds == 140.0
