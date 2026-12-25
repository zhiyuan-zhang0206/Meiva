"""End-to-end real-SQLite `agent.db` Golden Replay across Claude, Codex, and Antigravity.

Reuses the repository's sanitized `(stream.jsonl, record.jsonl)` golden fixtures offline (no
external CLI binaries):
1. Seeds an inbound user message in `host_inbox` and a pending `timeline_items` row.
2. Runs live stream events through `ProviderWorkSteps` and persists them via `show_step` into a
   real file-backed SQLite `agent.db` (`AGENT_DB.ddl`).
3. Runs `scan_external_record` -> `external_evidence` -> `write_projection` against the matching
   `record.jsonl` and verifies zero duplicate items, zero `projection_gap` rows, expected
   `host_projected_turns` status, and full idempotency on replay.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    AssistantText,
    ReasoningText,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnStarted,
)
from base.api_contracts.harness.arp.events import (
    TurnOrigin as ArpTurnOrigin,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    request_body,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    projected_block_key,
    transcript_paths,
)
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.mapping import StreamedMessage, map_message
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.provider.records.work_steps import ProviderWorkSteps
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    external_evidence,
    observed_turn,
    plan_turn_evidence,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
    read_projected_turn_inputs,
    record_input_keys,
)
from meiva_meta_harness.agent_host.invocation.settlement.timeline_display import show_step
from meiva_meta_harness.agent_host.invocation.settlement.turn_rows import record_projection_gap
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from meiva_meta_harness.domain.inbox.sqlite_store import insert_inbound
from meiva_meta_harness.domain.timeline.mapping import timeline_item_write_from_item
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_REPO_ROOT = Path(__file__).resolve().parents[5]
_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_USER = OriginPrincipal("user:golden")
_NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
_CLAUDE_SESSION = "10000001-0000-4000-8000-100000000001"
_CODEX_SESSION = "10000002-0000-4000-8000-000000000001"
_CODEX_TURN = "10000002-0000-4000-8000-000000000002"
_AGY_SESSION = "10000003-0000-4000-8000-000000000001"


def _open_agent_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def _seed_inbound(
    conn: sqlite3.Connection, key: str, text: str, *, harness: Harness
) -> tuple[int, str]:
    request = InboundRequest(_AGENT, _USER, OperationKey(key), InboxKind.USER, text)
    receipt = insert_inbound(conn, request, digest=request_digest(request))
    _ = TimelineStoreV4().upsert_item(
        conn,
        TimelineItemWrite(
            item_id=f"inbox:{receipt.inbox_id}",
            turn_id=None,
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.PENDING,
            payload=text,
            created_at=_NOW.isoformat(),
            inbox_id=receipt.inbox_id,
            meta=TimelineItemMeta(harness=harness),
        ),
    )
    return receipt.inbox_id, receipt.inbox_operation_id


def _load_jsonl(path: Path) -> list[dict[str, object]]:
    rows = [
        object_of(json.loads, line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [row for row in rows if is_object_dict(row)]


def _upsert_live_events(
    conn: sqlite3.Connection,
    events: list[ArpEvent],
    *,
    harness: Harness,
    session_id: str,
    turn_id: str,
    input_key: str,
) -> int:
    published = 0

    async def publish(item: TimelineItem) -> None:
        nonlocal published
        published += 1
        _ = show_step(
            conn,
            timeline_item_write_from_item(
                item,
                item_id=item.item_id,
                turn_id=turn_id,
                status=(
                    TimelineItemStatus.STREAMING
                    if item.activity_pending
                    else TimelineItemStatus.COMPLETED
                ),
                harness=harness,
                session_id=session_id,
                provider_turn_id=turn_id,
            ),
        )

    async def run() -> None:
        steps = ProviderWorkSteps(publish=publish, clock=lambda: _NOW)
        origin = (turn_id, 0)
        await steps.observe(
            TurnStarted(turn_id, ArpTurnOrigin.INPUT, (input_key,), 0),
            origin,
            admitted=True,
            input_key=input_key,
            input_keys=(input_key,),
        )
        for event in events:
            await steps.observe(
                event,
                origin,
                admitted=True,
                input_key=input_key,
                input_keys=(input_key,),
            )
        await steps.finish()

    asyncio.run(run())
    return published


def _assert_timeline_invariants(
    conn: sqlite3.Connection,
    *,
    expected_status: ProjectedTurnStatus,
    expected_inbox_id: int,
    turn_key: str,
    expect_reply: bool,
) -> None:
    item_ids: list[str] = []
    for row in object_sequence(
        conn.execute("SELECT item_id FROM timeline_items ORDER BY seq").fetchall()
    ):
        match row:
            case (object() as item_id,):
                item_ids.append(str(item_id))
            case other:
                raise AssertionError(f"Expected 1-column item_id row, got {other!r}")
    assert len(item_ids) == len(set(item_ids)), f"Duplicate timeline item_ids: {item_ids}"

    # Verify projection gaps (stored as timeline_items with source='projection_gap' since v7).
    gap_count = object_of(
        conn.execute("SELECT COUNT(*) FROM timeline_items WHERE source = 'projection_gap'").fetchone
    )
    assert gap_count == (0,)

    # Verify no duplicate assistant_message / reasoning / tool_call content inside the turn.
    non_empty_rows = conn.execute(
        "SELECT kind, payload FROM timeline_items "
        "WHERE kind IN ('assistant_message', 'reasoning', 'tool_call') AND payload <> ''"
    ).fetchall()
    assert len(non_empty_rows) == len(set(non_empty_rows)), (
        f"Duplicate timeline rows after live+record merge: {non_empty_rows}"
    )

    stored_turn = read_projected_turn(conn, turn_key)
    assert stored_turn is not None
    assert stored_turn.status is expected_status
    assert read_projected_turn_inputs(conn, turn_key) == (expected_inbox_id,)
    if expect_reply:
        assert stored_turn.reply_item_id is not None
    elif expected_status is ProjectedTurnStatus.COMPLETED:
        assistant_rows = object_of(
            conn.execute(
                "SELECT COUNT(*) FROM timeline_items WHERE kind = 'assistant_message'"
            ).fetchone
        )
        match assistant_rows:
            case (int() as count,):
                assert count >= 1
            case other:
                raise AssertionError(f"Expected integer count row, got {other!r}")


def _reconcile_and_check_idempotent(
    conn: sqlite3.Connection,
    source: ExternalRecordSource,
    session_id: str,
    *,
    expected_status: ProjectedTurnStatus,
    expected_inbox_id: int,
    expect_reply: bool,
    fallback_model: str = "golden-model",
) -> None:
    keys = record_input_keys(conn)
    scan = scan_external_record(source, session_id, keys, now=_NOW)
    for gap in scan.gaps:
        record_projection_gap(conn, gap)
    assert not scan.gaps, f"Unexpected projection gaps: {scan.gaps}"
    assert len(scan.turns) == 1
    observation = scan.turns[0]
    profile = RecordProfile(
        harness=source.harness,
        provider_home=source.provider_home,
        workspace=source.workspace,
        fallback_model=fallback_model,
    )

    def apply_once() -> None:
        batch = RecordAnalysisBatch(load_record_analysis)
        stored = read_projected_turn(conn, observation.turn_key) or observed_turn(observation)
        evidence = plan_turn_evidence(
            stored,
            lambda: external_evidence(
                profile,
                stored,
                observation.input_keys[0] if observation.input_keys else None,
                analyses=batch,
                input_keys=lambda: record_input_keys(conn),
            ),
        )
        _ = write_projection(conn, observation, evidence, now=_NOW)

    apply_once()
    _assert_timeline_invariants(
        conn,
        expected_status=expected_status,
        expected_inbox_id=expected_inbox_id,
        turn_key=observation.turn_key,
        expect_reply=expect_reply,
    )
    snapshot_items = conn.execute(
        "SELECT item_id, kind, status, payload FROM timeline_items ORDER BY seq"
    ).fetchall()
    snapshot_turn = read_projected_turn(conn, observation.turn_key)

    # Re-run reconciliation: real SQLite state must remain completely unchanged.
    apply_once()
    assert (
        conn.execute(
            "SELECT item_id, kind, status, payload FROM timeline_items ORDER BY seq"
        ).fetchall()
        == snapshot_items
    )
    assert read_projected_turn(conn, observation.turn_key) == snapshot_turn


def _claude_stream_events(stream_path: Path, turn_id: str) -> list[ArpEvent]:
    streamed = StreamedMessage()
    events: list[ArpEvent] = []
    for frame in _load_jsonl(stream_path):
        events.extend(map_message(frame, turn_id=turn_id, streamed=streamed))
    return events


@pytest.mark.parametrize("scenario", ["blank_text_block", "non_streaming_fallback"])
def test_claude_golden_replay_in_real_agent_db(tmp_path: Path, scenario: str) -> None:
    fixture_dir = _REPO_ROOT / "base/lm/harness/claude/tests/fixtures/streaming" / scenario
    conn = _open_agent_db(tmp_path / "agent.db")
    inbox_id, op_id = _seed_inbound(
        conn, f"claude-{scenario}", "do it", harness=Harness.CLAUDE_CODE
    )
    opening_uuid = key_uuid(op_id)

    record_rows = _load_jsonl(fixture_dir / "record.jsonl")
    first_uuid = str(record_rows[0]["uuid"])
    rewritten_lines: list[str] = []
    for row in record_rows:
        encoded = json.dumps(row).replace(first_uuid, opening_uuid)
        rewritten_lines.append(encoded)
    claude_home = tmp_path / ".claude"
    workspace = tmp_path / "work"
    claude_home.mkdir()
    workspace.mkdir()
    target = project_record_path(claude_home, workspace, _CLAUDE_SESSION)
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = target.write_text("\n".join(rewritten_lines) + "\n", encoding="utf-8")

    live_events = _claude_stream_events(fixture_dir / "stream.jsonl", turn_id=opening_uuid)
    assert (
        _upsert_live_events(
            conn,
            live_events,
            harness=Harness.CLAUDE_CODE,
            session_id=_CLAUDE_SESSION,
            turn_id=opening_uuid,
            input_key=op_id,
        )
        > 0
    )

    source = ExternalRecordSource("claude_code", claude_home, workspace)
    _reconcile_and_check_idempotent(
        conn,
        source,
        _CLAUDE_SESSION,
        expected_status=ProjectedTurnStatus.COMPLETED,
        expected_inbox_id=inbox_id,
        expect_reply=True,
    )


def _codex_completed_events(item: dict[str, object], turn_id: str) -> list[ArpEvent]:
    item_type = item.get("type")
    item_id = item.get("id")
    if not isinstance(item_id, str):
        return []
    if item_type == "agentMessage":
        text = item.get("text")
        return (
            [AssistantText(turn_id, text, block=item_id, already_streamed=True)]
            if isinstance(text, str)
            else []
        )
    if item_type == "reasoning":
        summary = item.get("summary")
        text = "".join(str(part) for part in summary) if is_object_list(summary) else ""
        return [ReasoningText(turn_id, text, block=item_id)] if text else []
    if item_type == "commandExecution":
        events: list[ArpEvent] = [
            ToolUse(
                turn_id,
                item_id,
                "commandExecution",
                {"command": item.get("command")},
                block=item_id,
            )
        ]
        output = item.get("aggregatedOutput")
        if isinstance(output, str):
            events.append(ToolResult(turn_id, item_id, False, output))
        return events
    return []


def _codex_stream_events(stream_path: Path, turn_id: str) -> list[ArpEvent]:
    events: list[ArpEvent] = []
    for frame in _load_jsonl(stream_path):
        method, params = frame.get("method"), frame.get("params")
        if not isinstance(method, str) or not is_object_dict(params):
            continue
        if method == "item/agentMessage/delta":
            item_id, delta = params.get("itemId"), params.get("delta")
            if isinstance(item_id, str) and isinstance(delta, str):
                events.append(TextDelta(turn_id, delta, block=item_id))
        elif method == "item/completed":
            item = params.get("item")
            if is_object_dict(item):
                events.extend(_codex_completed_events(item, turn_id))
    return events


def _codex_user_prompt(raw_records: list[dict[str, object]]) -> str:
    for entry in raw_records:
        row = entry.get("row")
        payload = row.get("payload") if is_object_dict(row) else None
        item = (
            payload.get("item")
            if is_object_dict(payload) and payload.get("type") == "item_completed"
            else None
        )
        if is_object_dict(item) and item.get("type") == "UserMessage":
            content = item.get("content")
            if is_object_list(content) and content and is_object_dict(content[0]):
                return str(content[0].get("text", "golden prompt"))
    return "golden prompt"


def _bind_codex_user_message(row: object, op_id: str) -> object:
    if not is_object_dict(row):
        return row
    payload = row.get("payload")
    if not is_object_dict(payload) or payload.get("type") != "item_completed":
        return row
    item = payload.get("item")
    if not is_object_dict(item) or item.get("type") != "UserMessage":
        return row
    return {**row, "payload": {**payload, "item": {**item, "client_id": op_id}}}


@pytest.mark.parametrize(
    ("scenario", "expected_status", "expect_reply"),
    [
        ("text_only", ProjectedTurnStatus.COMPLETED, False),
        ("commentary_command_final", ProjectedTurnStatus.COMPLETED, False),
        ("reasoning_summary", ProjectedTurnStatus.COMPLETED, False),
        ("interrupt_text", ProjectedTurnStatus.INTERRUPTED, False),
    ],
)
def test_codex_golden_replay_in_real_agent_db(
    tmp_path: Path,
    scenario: str,
    expected_status: ProjectedTurnStatus,
    expect_reply: bool,
) -> None:
    fixture_dir = _REPO_ROOT / "base/lm/harness/codex/tests/fixtures/streaming" / scenario
    conn = _open_agent_db(tmp_path / "agent.db")
    raw_records = _load_jsonl(fixture_dir / "record.jsonl")
    user_text = _codex_user_prompt(raw_records)
    inbox_id, op_id = _seed_inbound(conn, f"codex-{scenario}", user_text, harness=Harness.CODEX)
    lines = [
        json.dumps(_bind_codex_user_message(entry["row"], op_id))
        .replace("$thread", _CODEX_SESSION)
        .replace("$turn", _CODEX_TURN)
        for entry in raw_records
    ]
    codex_home = tmp_path / ".codex"
    rollout = (
        codex_home / "sessions/2026/01/01" / f"rollout-2026-01-01T00-00-01-{_CODEX_SESSION}.jsonl"
    )
    rollout.parent.mkdir(parents=True, exist_ok=True)
    _ = rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")

    live_events = _codex_stream_events(fixture_dir / "stream.jsonl", turn_id=_CODEX_TURN)
    assert (
        _upsert_live_events(
            conn,
            live_events,
            harness=Harness.CODEX,
            session_id=_CODEX_SESSION,
            turn_id=_CODEX_TURN,
            input_key=op_id,
        )
        > 0
    )

    source = ExternalRecordSource("codex", codex_home)
    _reconcile_and_check_idempotent(
        conn,
        source,
        _CODEX_SESSION,
        expected_status=expected_status,
        expected_inbox_id=inbox_id,
        expect_reply=expect_reply,
    )


def _agy_update_event(
    update: dict[str, object],
    turn_id: str,
    *,
    input_key: str,
    tool_blocks: tuple[str, ...],
    tool_cursor: int,
    call_blocks: dict[str, str],
) -> tuple[ArpEvent | None, int]:
    kind = update.get("sessionUpdate")
    if kind == "tool_call":
        call_id, name, args = update.get("toolCallId"), update.get("name"), update.get("rawInput")
        if isinstance(call_id, str) and isinstance(name, str) and is_object_dict(args):
            block = tool_blocks[tool_cursor]
            call_blocks[call_id] = block
            return (
                ToolUse(turn_id, call_id, name, args, block=block, record_input_key=input_key),
                tool_cursor + 1,
            )
    elif kind == "tool_call_update":
        call_id, raw_out = update.get("toolCallId"), update.get("rawOutput")
        output = raw_out.get("output") if is_object_dict(raw_out) else None
        if isinstance(call_id, str) and isinstance(output, str):
            return ToolResult(
                turn_id, call_id, False, output, block=call_blocks.get(call_id)
            ), tool_cursor
    return None, tool_cursor


def _agy_stream_events(
    stream_path: Path,
    turn_id: str,
    *,
    input_key: str,
    text_block: str,
    tool_blocks: tuple[str, ...],
) -> list[ArpEvent]:
    events: list[ArpEvent] = []
    text_parts: list[str] = []
    tool_cursor = 0
    call_blocks: dict[str, str] = {}
    for frame in _load_jsonl(stream_path):
        params = frame.get("params")
        update = params.get("update") if is_object_dict(params) else None
        if not is_object_dict(update):
            continue
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content")
            if is_object_dict(content) and isinstance(content.get("text"), str):
                text_parts.append(str(content["text"]))
            continue
        event, tool_cursor = _agy_update_event(
            update,
            turn_id,
            input_key=input_key,
            tool_blocks=tool_blocks,
            tool_cursor=tool_cursor,
            call_blocks=call_blocks,
        )
        if event is not None:
            events.append(event)
    if text_parts:
        events.append(AssistantText(turn_id, "".join(text_parts), block=text_block))
    return events


def _agy_block_keys(rows: list[dict[str, object]]) -> tuple[str, tuple[str, ...]]:
    offsets: list[int] = []
    cursor = 0
    for row in rows:
        offsets.append(cursor)
        cursor += len((json.dumps(row) + "\n").encode("utf-8"))
    offset_tuple = tuple(offsets)
    text_block = next(
        key
        for idx, row in enumerate(rows)
        if row.get("type") == "PLANNER_RESPONSE"
        and row.get("content")
        and (key := projected_block_key(offset_tuple, (idx, "content", 0))) is not None
    )
    tool_blocks: list[str] = []
    for idx, row in enumerate(rows):
        calls = row.get("tool_calls")
        if row.get("type") == "PLANNER_RESPONSE" and is_object_list(calls):
            for call_idx in range(len(calls)):
                key = projected_block_key(offset_tuple, (idx, "tool", call_idx))
                if key is not None:
                    tool_blocks.append(key)
    return text_block, tuple(tool_blocks)


def _write_agy_fixture_and_ledger(
    agy_home: Path, rows: list[dict[str, object]], op_id: str
) -> None:
    full_path = transcript_paths(_AGY_SESSION, home=agy_home)[0]
    full_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = b"".join((json.dumps(row) + "\n").encode("utf-8") for row in rows)
    _ = full_path.write_bytes(raw_bytes)
    first_row = rows[0]
    ledger = inputs_path(full_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    body = request_body(str(first_row["content"]))
    assert body is not None
    record_sent_input(ledger, key=op_id, min_offset=0, text_sha256=text_sha256(body), image_count=0)
    record_bound_inputs(ledger, {0: BoundInput(op_id, 0, input_row_digest(first_row))})


@pytest.mark.parametrize("scenario", ["text_only", "tool_call"])
def test_antigravity_golden_replay_in_real_agent_db(tmp_path: Path, scenario: str) -> None:
    fixture_dir = _REPO_ROOT / "base/lm/harness/antigravity/tests/fixtures/streaming" / scenario
    conn = _open_agent_db(tmp_path / "agent.db")
    raw_records = _load_jsonl(fixture_dir / "record.jsonl")
    rows = [entry["row"] for entry in raw_records if is_object_dict(entry["row"])]
    body_text = (
        str(rows[0]["content"]).removeprefix("<USER_REQUEST>\n").removesuffix("\n</USER_REQUEST>")
    )
    inbox_id, op_id = _seed_inbound(conn, f"agy-{scenario}", body_text, harness=Harness.ANTIGRAVITY)

    agy_home = tmp_path / ".gemini"
    _write_agy_fixture_and_ledger(agy_home, rows, op_id)
    text_block, tool_blocks = _agy_block_keys(rows)
    turn_id = f"agy:{_AGY_SESSION}:0"
    live_events = _agy_stream_events(
        fixture_dir / "stream.jsonl",
        turn_id=turn_id,
        input_key=op_id,
        text_block=text_block,
        tool_blocks=tool_blocks,
    )
    assert (
        _upsert_live_events(
            conn,
            live_events,
            harness=Harness.ANTIGRAVITY,
            session_id=_AGY_SESSION,
            turn_id=turn_id,
            input_key=op_id,
        )
        > 0
    )

    source = ExternalRecordSource("antigravity", agy_home)
    _reconcile_and_check_idempotent(
        conn,
        source,
        _AGY_SESSION,
        expected_status=ProjectedTurnStatus.COMPLETED,
        expected_inbox_id=inbox_id,
        expect_reply=False,
    )
