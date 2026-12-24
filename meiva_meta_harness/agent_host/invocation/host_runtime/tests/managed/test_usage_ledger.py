from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock, get_ident
from typing import Literal
from uuid import UUID, uuid4

import pytest

from base.agents.messages.reply_intent import REPLY_VISIBILITY_RESEND
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.host.health import SideServiceHealth
from base.clock.tests.fakes import clock_at
from base.daemon.side_services import SideServices
from base.db.sqlite.schema import SchemaVersionError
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
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import (
    HostAttentionService,
    ensure_host_db,
    summarize_host_attention,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    LocalHostActivity,
    merge_activity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity_contracts import (
    ActivityRequest,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.usage_ledger import (
    HostUsageLedgerService,
    query_usage_window,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.startup import (
    ObservationCommit,
    ProjectedCommit,
    record_observations,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import (
    RecordAnalysis,
    RecordAnalysisBatch,
    RecordAnalysisKey,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.provider.recorded_calls import RecordHome
from meiva_meta_harness.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    price_usage_row,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import RecordProfile
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
from meiva_meta_harness.browser_http.contracts.attention import AttentionFocusIn
from meiva_meta_harness.domain.inbox.attention.model import UserSend
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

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
    record_hosted(writes.node.host_db, _AGENT)
    return writes


def _inbox_key(writes: HostLocalWrites, text: str) -> str:
    inbound = InboundRequest(
        _AGENT,
        OriginPrincipal(f"user:{CLUSTER}"),
        OperationKey(f"node-send-v2:{uuid4()}"),
        InboxKind.USER,
        text,
    )
    return writes.accept(inbound).receipt.inbox_operation_id


async def _project(
    writes: HostLocalWrites,
    source: ExternalRecordSource,
    key: str,
    model: str,
) -> tuple[ProjectedCommit, ...]:
    scanned = scan_external_record(source, _SESSION, (key,), now=_NOW)
    assert len(scanned.turns) == 1 and not scanned.gaps
    profile = RecordProfile(source.harness, source.provider_home, source.workspace, model)
    committed = await record_observations(
        writes,
        clock_at(_NOW),
        lambda _agent, _: profile,
        _AGENT,
        scanned.turns,
        scanned.gaps,
    )
    assert not committed.gaps
    books = RecordedCallBooks(writes, load_price_book(), booked_from=_NOW - timedelta(days=1))
    await books.book(
        _AGENT,
        RecordHome(source.harness, source.provider_home),
        (_SESSION,),
        fallback_model=model,
        now=_NOW,
    )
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
    prices = load_price_book()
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


def _write_codex_fixture(
    tmp_path: Path,
    codex_input_key: str,
    *,
    codex_turn_id: str = "0190a000-0000-7000-8000-000000000077",
) -> tuple[Path, Path]:
    codex_home = (tmp_path / "codex").resolve()
    codex_file = (
        codex_home / "sessions" / "2026" / "12" / "15" / f"rollout-2026-12-15-{_SESSION}.jsonl"
    )
    codex_file.parent.mkdir(parents=True, exist_ok=True)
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


async def test_projections_commit_claude_codex_and_antigravity_call_usage(tmp_path: Path) -> None:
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
        assert await _project(writes, source, key, model)
        assert not await _project(writes, source, key, model)

    with writes.local_turn_transaction(_AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT count(*) FROM host_inbox WHERE operation_key = ?",
            (f"reply-visibility:{claude_key}",),
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT content FROM host_inbox WHERE operation_key = ?",
            (f"reply-visibility:{claude_key}",),
        ).fetchone() == (REPLY_VISIBILITY_RESEND,)

    service = HostUsageLedgerService(writes, now=lambda: _NOW, lookup_alias=lambda _agent: 305)
    payload = service.query_activity(_AGENT, hours=1)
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
    assert service.query_activity(_AGENT, hours=1) == payload


async def test_activity_reads_exact_window_from_canonical_ledger_and_projection(
    tmp_path: Path,
) -> None:
    writes = _build_node(tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    key = _inbox_key(writes, "claude")
    claude_home, _ = _write_claude_fixture(tmp_path, workspace, key)
    _ = await _project(
        writes,
        ExternalRecordSource("claude_code", claude_home, workspace),
        key,
        "claude-sonnet-5-5",
    )

    host_db = ensure_host_db(tmp_path / "home" / "state")
    attention = HostAttentionService(
        tmp_path / "home" / "turn-activity.sqlite3",
        host_db,
        "mini",
        False,
        lambda: _NOW,
    )
    attention.check()
    reader = LocalHostActivity(
        "mini",
        lambda: _NOW,
        writes,
        lambda: (_AGENT,),
        load_price_book(),
        attention,
    )
    request = ActivityRequest(ingress="mini", as_of=_NOW + timedelta(seconds=1), hours=1)
    local = reader.snapshot(request, running=1)
    snap = merge_activity(local, (), ("air",), None)
    assert snap.unavailable_hosts == ("air",)
    assert snap.running == 1
    assert snap.activity is not None and snap.activity.agents == 1
    assert snap.activity.started == snap.activity.completed == 1
    assert snap.tokens is not None and snap.tokens.input > 0
    assert snap.subscription_cost_usd is not None and snap.subscription_cost_usd > 0
    assert snap.cost_usd == 0.0
    later = request.model_copy(update={"hours": 0, "as_of": _NOW + timedelta(minutes=6)})
    assert reader.snapshot(later, running=0).turn_activity_hourly == ()


async def test_local_host_activity_tracks_and_summarizes_attention(tmp_path: Path) -> None:
    now = _NOW
    host_db = ensure_host_db(tmp_path / "home" / "state")
    seq = iter(("span-1", "span-2", "span-3"))
    attention = HostAttentionService(
        tmp_path / "home" / "turn-activity.sqlite3",
        host_db,
        "mini",
        False,
        lambda: now,
        mint_span_id=lambda: next(seq),
    )
    attention.check()

    status, _, _ = await attention.record_focus(
        AttentionFocusIn.model_validate_json(
            b'{"client_id":"tab-a","agent_uuid":"0190a000-0000-7000-8000-000000000305"}'
        )
    )
    assert status == 202
    now += timedelta(seconds=20)
    attention.record_user_send(
        UUID("0190a000-0000-7000-8000-000000000305"), now - timedelta(seconds=5)
    )
    status, _, _ = await attention.record_focus(
        AttentionFocusIn.model_validate_json(
            b'{"client_id":"tab-a","agent_uuid":"0190a000-0000-7000-8000-000000000306"}'
        )
    )
    assert status == 202
    now += timedelta(minutes=2)
    status, _, _ = await attention.record_focus(
        AttentionFocusIn.model_validate_json(b'{"client_id":"tab-a","agent_uuid":null}')
    )
    assert status == 202

    start = now - timedelta(hours=1)
    until = now + timedelta(microseconds=1)
    found = attention.read(start, until)
    assert found is not None
    spans, sends = found
    events = tuple(event for span in spans for event in span.events())
    messages = tuple(UserSend(at=row.at, agent_uuid=row.agent_uuid) for row in sends)
    snap = summarize_host_attention(events, messages, since=start, until=until)
    assert (snap.switches, snap.looks, snap.glances, snap.looks_without_message, snap.messages) == (
        1,
        2,
        1,
        1,
        1,
    )
    assert snap.focused_seconds == 140.0
    assert snap.mean_look_seconds == 70.0
    assert snap.quiet_seconds is None
    tz_snap = summarize_host_attention(
        events,
        messages,
        since=start,
        until=until,
        default_timezone="America/Los_Angeles",
    )
    assert tz_snap.quiet_seconds == 140.0


def _write_agy_replay(path: Path, keys: tuple[str, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as record, inputs_path(path).open("w", encoding="utf-8") as journal:
        for index, key in enumerate(keys):
            offset = record.tell()
            prompt = {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "step_index": 2 * index,
                "content": "<USER_REQUEST>\nhello\n</USER_REQUEST>",
            }
            reply = {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "step_index": 2 * index + 1,
                "content": "MEIVA_DISPLAY_TO_USER\n" + "reply " * 512,
            }
            _ = record.write((json.dumps(prompt) + "\n" + json.dumps(reply) + "\n").encode())
            sent = {
                "kind": "sent",
                "key": key,
                "min_offset": offset,
                "text_sha256": text_sha256("hello"),
                "image_count": 0,
            }
            bound = {
                "kind": "bound",
                "key": key,
                "offset": offset,
                "row_digest": input_row_digest(prompt),
            }
            _ = journal.write(json.dumps(sent) + "\n" + json.dumps(bound) + "\n")


@pytest.mark.parametrize("reuse_scan", [False, True])
async def test_large_antigravity_replay_uses_one_analysis(
    tmp_path: Path, *, reuse_scan: bool
) -> None:
    writes = _build_node(tmp_path / "host")
    keys = tuple(_inbox_key(writes, "hello") for _ in range(240))
    provider_home = tmp_path / "agy"
    path = transcript_paths(_SESSION, home=provider_home)[0]
    _write_agy_replay(path, keys)
    profile = RecordProfile("antigravity", provider_home)
    source = ExternalRecordSource("antigravity", provider_home)
    loaded: list[RecordAnalysisKey] = []
    main_thread = get_ident()

    def load(key: RecordAnalysisKey, inputs: Sequence[str]) -> RecordAnalysis | None:
        assert get_ident() != main_thread
        loaded.append(key)
        return load_record_analysis(key, inputs)

    analyses = RecordAnalysisBatch(load)
    scan = await asyncio.to_thread(
        scan_external_record,
        source,
        _SESSION,
        keys,
        now=_NOW,
        analyses=analyses if reuse_scan else None,
    )
    assert len(scan.turns) == len(keys) and not scan.gaps
    committed = await record_observations(
        writes,
        clock_at(_NOW),
        lambda _agent, _: profile,
        _AGENT,
        scan.turns,
        (),
        analyses=analyses,
    )
    assert not committed.gaps
    assert tuple(item.observation for item in committed.turns) == scan.turns
    assert loaded == [("antigravity", provider_home, None, _SESSION)]
    path.unlink()
    inputs_path(path).unlink()
    skipped = await record_observations(
        writes,
        clock_at(_NOW),
        lambda _agent, _: profile,
        _AGENT,
        scan.turns,
        (),
        analyses=RecordAnalysisBatch(load),
    )
    assert skipped.turns == skipped.gaps == ()
    assert len(loaded) == 1


@pytest.mark.parametrize("harness", ["claude_code", "codex"])
async def test_external_turns_share_batch_analysis(
    tmp_path: Path, harness: Literal["claude_code", "codex"]
) -> None:
    writes = _build_node(tmp_path / "host")
    first, second = (_inbox_key(writes, "go") for _ in range(2))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if harness == "claude_code":
        home, path = _write_claude_fixture(tmp_path, workspace, first)
        _, other = _write_claude_fixture(tmp_path / "second", workspace, second)
        tail = other.read_bytes().replace(b"msg_claude_1", b"msg_claude_2")
        tail = tail.replace(
            b"00000000-0000-4000-8000-000000000001", b"00000000-0000-4000-8000-000000000003"
        )
        tail = tail.replace(
            b"00000000-0000-4000-8000-000000000002", b"00000000-0000-4000-8000-000000000004"
        )
    else:
        home, path = _write_codex_fixture(tmp_path, first)
        _, other = _write_codex_fixture(
            tmp_path / "second", second, codex_turn_id="0190a000-0000-7000-8000-000000000078"
        )
        tail = other.read_bytes().split(b"\n", 1)[1].replace(b'"id": "u1"', b'"id": "u2"')
        tail = tail.replace(b'"id": "a1"', b'"id": "a2"')
    with path.open("ab") as stream:
        _ = stream.write(tail)
    source = ExternalRecordSource(harness, home, workspace)
    profile = RecordProfile(harness, home, workspace)
    scan = scan_external_record(source, _SESSION, (first, second), now=_NOW)
    assert len(scan.turns) == 2 and not scan.gaps
    loaded: list[RecordAnalysisKey] = []

    def load(key: RecordAnalysisKey, inputs: Sequence[str]) -> RecordAnalysis | None:
        loaded.append(key)
        return load_record_analysis(key, inputs)

    result = await record_observations(
        writes,
        clock_at(_NOW),
        lambda _agent, _: profile,
        _AGENT,
        scan.turns,
        (),
        analyses=RecordAnalysisBatch(load),
    )
    assert not result.gaps
    assert tuple(item.observation for item in result.turns) == scan.turns
    assert loaded == [(harness, home, workspace, _SESSION)]


@pytest.mark.parametrize("change", ["transcript", "journal"])
async def test_a_record_that_grows_during_projection_is_no_fault(
    tmp_path: Path, change: str
) -> None:
    writes = _build_node(tmp_path / "host")
    first, second = _inbox_key(writes, "hello"), _inbox_key(writes, "hello again")
    provider_home = tmp_path / "agy"
    path = transcript_paths(_SESSION, home=provider_home)[0]
    _write_agy_replay(path, (first, second))
    whole, inputs = path.read_bytes(), inputs_path(path).read_bytes()
    cut = len(whole) // 2
    assert whole[:cut].endswith(b"\n")
    _ = path.write_bytes(whole[:cut])
    source = ExternalRecordSource("antigravity", provider_home)

    async def read(during: Callable[[], None]) -> ObservationCommit:
        analyses = RecordAnalysisBatch(load_record_analysis)
        scan = scan_external_record(
            source, _SESSION, (first, second), now=_NOW, writer_alive=True, analyses=analyses
        )
        during()
        return await record_observations(
            writes,
            clock_at(_NOW),
            lambda _agent, _: RecordProfile("antigravity", provider_home),
            _AGENT,
            scan.turns,
            scan.gaps,
            analyses=analyses,
        )

    def grow() -> None:
        if change == "journal":
            inputs_path(path).touch()
        else:
            _ = path.write_bytes(whole)

    during = await read(grow)
    assert not during.gaps and [turn.observation.input_keys for turn in during.turns] == [(first,)]
    # The next read finds what was added, once.
    _ = path.write_bytes(whole)
    _ = inputs_path(path).write_bytes(inputs)
    after = await read(lambda: None)
    assert not after.gaps and [turn.observation.input_keys for turn in after.turns] == [(second,)]
    assert not (await read(lambda: None)).turns


async def test_unreadable_turn_evidence_records_a_gap_and_a_later_read_commits(
    tmp_path: Path,
) -> None:
    writes = _build_node(tmp_path / "host")
    key = _inbox_key(writes, "hello")
    provider_home = tmp_path / "agy"
    _write_agy_replay(transcript_paths(_SESSION, home=provider_home)[0], (key,))
    profile = RecordProfile("antigravity", provider_home)
    source = ExternalRecordSource("antigravity", provider_home)
    scan = scan_external_record(source, _SESSION, (key,), now=_NOW)
    (observed,) = scan.turns

    def unreadable(_key: RecordAnalysisKey, _inputs: Sequence[str]) -> RecordAnalysis | None:
        raise OSError("unreadable work row")

    async def record(analyses: RecordAnalysisBatch) -> ObservationCommit:
        return await record_observations(
            writes,
            clock_at(_NOW),
            lambda _agent, _: profile,
            _AGENT,
            scan.turns,
            (),
            analyses=analyses,
        )

    def stored() -> tuple[bool, list[str]]:
        with writes.local_turn_transaction(_AGENT, write=False) as (conn, _):
            refs: list[tuple[str]] = conn.execute(
                "SELECT json_extract(meta_json, '$.source_ref') FROM timeline_items "
                "WHERE source = 'projection_gap'"
            ).fetchall()
            return (
                read_projected_turn(conn, observed.turn_key) is not None,
                [source_ref for (source_ref,) in refs],
            )

    failed = await record(RecordAnalysisBatch(unreadable))
    assert not failed.turns
    assert [gap.detail for gap in failed.gaps] == ["OSError: unreadable work row"]
    assert stored() == (False, [f"record:{observed.turn_key}"])

    assert not (await record(RecordAnalysisBatch(load_record_analysis))).gaps
    assert stored()[0]


def test_recorded_user_sends_are_kept_across_host_starts(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "home" / "state")
    turn_db = tmp_path / "home" / "turn-activity.sqlite3"
    attention = HostAttentionService(turn_db, host_db, "mini", False, lambda: _NOW)
    attention.check()
    long_ago = _NOW - timedelta(days=200)
    attention.record_user_send(UUID("0190a000-0000-7000-8000-000000000305"), long_ago)

    attention.check()

    found = attention.read(long_ago - timedelta(hours=1), long_ago + timedelta(hours=1))
    assert found is not None and [send.at for send in found[1]] == [long_ago]


async def _attention_is(side: SideServices, state: str) -> SideServiceHealth:
    async with asyncio.timeout(10):
        while True:
            (found,) = side.health()
            if found.state == state:
                return found
            await asyncio.sleep(0.01)


async def test_a_send_that_is_not_recorded_shows_until_one_is(tmp_path: Path) -> None:
    """The store opens and can be read; only the write of a send fails."""
    turn_db = tmp_path / "home" / "turn-activity.sqlite3"
    host_db = ensure_host_db(tmp_path / "home" / "state")
    attention = HostAttentionService(turn_db, host_db, "mini", False, lambda: _NOW)
    async with asyncio.TaskGroup() as tasks:
        side = SideServices(tasks, asyncio.Event(), 0.01, longest_retry_s=0.01, check_s=0.01)
        await side.keep_open("attention", attention.check)
        _ = await _attention_is(side, "up")
        with closing(sqlite3.connect(turn_db)) as conn:
            _ = conn.execute(
                "CREATE TRIGGER refuse BEFORE INSERT ON user_sends "
                "BEGIN SELECT RAISE(ABORT, 'no room for a send'); END"
            )
        await asyncio.to_thread(attention.record_user_send, _AGENT)
        found = await _attention_is(side, "degraded")
        assert found.reason is not None and "no room for a send" in found.reason

        with closing(sqlite3.connect(turn_db)) as conn:
            _ = conn.execute("DROP TRIGGER refuse")
        await asyncio.sleep(0.1)
        assert (await _attention_is(side, "degraded")).reason == found.reason
        await asyncio.to_thread(attention.record_user_send, _AGENT)
        _ = await _attention_is(side, "up")
        side.stop.set()


def test_a_send_store_that_does_not_open_costs_only_the_attention_summary(tmp_path: Path) -> None:
    writes = _build_node(tmp_path / "home")
    turn_db = tmp_path / "home" / "turn-activity.sqlite3"
    with closing(sqlite3.connect(turn_db)) as conn:
        _ = conn.execute("PRAGMA user_version = 99")
    attention = HostAttentionService(
        turn_db, ensure_host_db(tmp_path / "home" / "state"), "mini", False, lambda: _NOW
    )
    with pytest.raises(SchemaVersionError):
        attention.check()

    # A user's message goes through here, so it must not fail with the store.
    attention.record_user_send(_AGENT)
    reader = LocalHostActivity(
        "mini", lambda: _NOW, writes, lambda: (_AGENT,), load_price_book(), attention
    )
    request = ActivityRequest(ingress="mini", as_of=_NOW, hours=1)
    local = reader.snapshot(request, running=1)
    assert (local.attention_spans, local.user_sends) == (None, None)
    usage = merge_activity(local, (), (), None)
    assert usage.attention is None and usage.running == 1
