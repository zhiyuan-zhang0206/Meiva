from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND
from base.api_contracts.web.attention import AttentionFocusIn
from base.clock.tests.fakes import clock_at
from base.cluster.authority.peer_contract.tests.ids import CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.schemas.agent import AGENT_DB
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
from base.lm.pricing.archive import load_archive
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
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
from services.agent_runner.agent_host.invocation.host_runtime.serve.startup import (
    ProjectedCommit,
    record_observations,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    price_usage_row,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.agent_runner.agent_host.invocation.settlement.usage_rows import upsert_usage_rows

_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_SESSION = "0190a000-0000-7000-8000-000000009999"


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _build_node(home: Path) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    (home / str(_AGENT)).mkdir(parents=True, exist_ok=True)
    writes.activate(_AGENT)
    record_local(writes.node.host_db, writes.node.local_node, _AGENT)
    return writes


def _inbox_key(writes: HostLocalWrites, text: str) -> str:
    inbound = InboundRequest(
        _AGENT,
        OriginPrincipal(f"user:{CLUSTER}"),
        OperationKey(f"node-send-v2:{uuid4()}"),
        "chat",
        text,
    )
    return writes.accept(inbound).receipt.inbox_operation_id


def _project(
    writes: HostLocalWrites,
    source: ExternalRecordSource,
    key: str,
    model: str,
) -> tuple[ProjectedCommit, ...]:
    scanned = scan_external_record(source, _SESSION, (key,), now=_NOW)
    assert len(scanned.turns) == 1 and not scanned.gaps
    profile = RecordProfile(source.harness, source.provider_home, source.workspace, model)
    committed = record_observations(
        writes,
        clock_at(_NOW),
        lambda _agent, _: profile,
        None,
        _AGENT,
        scanned.turns,
        scanned.gaps,
    )
    assert not committed.gaps
    return committed.turns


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
        _ = conn.executescript(AGENT_DB.ddl)
        with conn:
            assert upsert_usage_rows(conn, rows) == 5
            assert upsert_usage_rows(conn, rows) == 0
        _assert_short_windows(conn)
        _assert_long_windows(conn)


def _write_claude_fixture(tmp_path: Path, workspace: Path, input_key: str) -> tuple[Path, Path]:
    claude_home = tmp_path / "claude"
    claude_file = project_record_path(claude_home, workspace, _SESSION)
    claude_file.parent.mkdir(parents=True, exist_ok=True)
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
    return claude_home, claude_file


def _write_codex_fixture(tmp_path: Path, codex_input_key: str) -> tuple[Path, Path]:
    codex_home = (tmp_path / "codex").resolve()
    codex_file = (
        codex_home / "sessions" / "2026" / "12" / "15" / f"rollout-2026-12-15-{_SESSION}.jsonl"
    )
    codex_file.parent.mkdir(parents=True, exist_ok=True)
    codex_turn_id = "0190a000-0000-7000-8000-000000000077"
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
    return codex_home, codex_file


def _write_agy_fixture(tmp_path: Path, key: str) -> tuple[Path, Path]:
    agy_home = tmp_path / "agy"
    agy_file = transcript_paths(_SESSION, home=agy_home)[0]
    agy_file.parent.mkdir(parents=True, exist_ok=True)
    agy_rows = [
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "step_index": 0,
            "content": "<USER_REQUEST>\nhello\n</USER_REQUEST>",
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


def test_projections_commit_claude_codex_and_antigravity_call_usage(tmp_path: Path) -> None:
    writes = _build_node(tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    claude_key = _inbox_key(writes, "claude")
    codex_key = _inbox_key(writes, "codex")
    agy_key = _inbox_key(writes, "agy")
    claude_home, claude_file = _write_claude_fixture(tmp_path, workspace, claude_key)
    codex_home, codex_file = _write_codex_fixture(tmp_path, codex_key)
    agy_home, agy_file = _write_agy_fixture(tmp_path, agy_key)

    for source, key, model in (
        (
            ExternalRecordSource("claude_code", claude_home, workspace),
            claude_key,
            "claude-sonnet-5-5",
        ),
        (ExternalRecordSource("codex", codex_home), codex_key, "gpt-6-sol"),
        (ExternalRecordSource("antigravity", agy_home), agy_key, "gemini-3.1-pro-preview"),
    ):
        assert _project(writes, source, key, model)
        assert not _project(writes, source, key, model)

    with writes.local_turn_transaction(_AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT count(*) FROM host_inbox_receipts WHERE operation_key = ?",
            (f"reply-visibility:{claude_key}",),
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT content FROM host_inbox WHERE id = (SELECT inbox_id FROM host_inbox_receipts "
            "WHERE operation_key = ?)",
            (f"reply-visibility:{claude_key}",),
        ).fetchone() == (REPLY_VISIBILITY_RESEND,)

    service = HostUsageLedgerService(writes, now=lambda: _NOW, lookup_alias=lambda _agent: 405)
    payload = service.query_activity(_AGENT, hours=1)
    assert (payload.agent_id, payload.window_hours) == (405, 1)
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
    assert service.query_activity(_AGENT, hours=1) == payload


def test_activity_snapshot_merges_local_turns_and_host_db_cluster_usage(tmp_path: Path) -> None:
    writes = _build_node(tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    key = _inbox_key(writes, "claude")
    claude_home, _ = _write_claude_fixture(tmp_path, workspace, key)
    (commit,) = _project(
        writes,
        ExternalRecordSource("claude_code", claude_home, workspace),
        key,
        "claude-sonnet-5-5",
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
    activity.record(_AGENT, commit.observation.turn_key, "running", _NOW)
    activity.record(_AGENT, commit.observation.turn_key, "completed", _NOW)

    usage_sync = HostUsageSync(
        writes=writes,
        host_db=host_db,
        local_node="mini",
        now=lambda: _NOW,
        prices=PriceBook(archive=load_archive(), plugin={}),
        list_agents=lambda: (_AGENT,),
        darwin=False,
    )
    usage_sync.on_rows_indexed(_AGENT, commit.usage_rows)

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

    status, _, _ = await activity.record_focus(
        AttentionFocusIn.model_validate_json(b'{"client_id":"tab-a","agent_id":405}')
    )
    assert status == 202
    now += timedelta(seconds=20)
    activity.record_user_send(405, now - timedelta(seconds=5))
    status, _, _ = await activity.record_focus(
        AttentionFocusIn.model_validate_json(b'{"client_id":"tab-a","agent_id":406}')
    )
    assert status == 202
    now += timedelta(minutes=2)
    status, _, _ = await activity.record_focus(
        AttentionFocusIn.model_validate_json(b'{"client_id":"tab-a","agent_id":null}')
    )
    assert status == 202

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
