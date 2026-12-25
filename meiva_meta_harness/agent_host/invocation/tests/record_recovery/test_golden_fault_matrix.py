"""23-scenario real-SQLite `agent.db` Golden Replay Fault Matrix (31 total with base suite).

Replays sanitized fault-matrix fixtures from `scripts/harness_lab/fixtures/` across Claude Code
(`2.1.358`), Codex (`0.180.0`), and Antigravity (`1.6.4`) through real `agent.db`,
`TimelineStoreV4`, `Projector`, and the production record readers:
- Verifies exact `host_projected_turns` status (`COMPLETED` / `FAILED` / `INTERRUPTED`).
- Enforces the PR #225 invariant: every `FAILED` turn has `failure_reason='provider_failed'` and
  non-empty diagnostic `failure_detail`.
- Enforces zero `projection_gap` rows and zero unexpected `UnreadRows` anomalies.
- Verifies `MEIVA_HIDE_FROM_USER` vs `MEIVA_DISPLAY_TO_USER` visibility (`user_facing`) and
  PR #216 / #220 / #234 / #239 regression contracts.
- Enforces idempotent double replay (re-running reconciliation yields identical `timeline_items`
  and `host_projected_turns` with zero duplicates).
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from loguru import logger

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.api_contracts.harness.arp.events import (
    ModelRerouted,
    RateLimitObserved,
    ToolProgress,
    is_droppable,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_mapping, object_of, object_sequence
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    request_body,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import EntryParser as ClaudeEntryParser
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.codex.notifications import (
    auth_recovery_from,
    mcp_tool_progress_from,
    model_reroute_from,
    rate_limits_from,
    safety_buffering_from,
)
from base.lm.harness.codex.transcript.window import EntryParser as CodexEntryParser
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnStatus,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    TurnEvidencePlan,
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
from meiva_meta_harness.agent_host.invocation.settlement.turn_rows import record_projection_gap
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from meiva_meta_harness.domain.inbox.sqlite_store import insert_inbound
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_REPO_ROOT = Path(__file__).resolve().parents[5]
_FIXTURE_ROOT = _REPO_ROOT / "scripts/harness_lab/fixtures"
_AGENT = UUID("0190a000-0000-7000-8000-000000000405")
_USER = OriginPrincipal("user:fault-matrix")
_NOW = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)
_CLAUDE_SESSION = "10000001-0000-4000-8000-000000000002"
_CODEX_SESSION = "10000002-0000-4000-8000-000000000001"
_AGY_SESSION = "10000003-0000-4000-8000-000000000001"
_STRIPPED_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _open_db(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "agent.db")
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def _seed_input(conn: sqlite3.Connection, key: str, text: str, harness: Harness) -> tuple[int, str]:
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
    return [
        row
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and is_object_dict(row := object_of(json.loads, line))
    ]


def _first_strings(conn: sqlite3.Connection, sql: str) -> list[str]:
    result: list[str] = []
    for row in object_sequence(conn.execute(sql).fetchall()):
        match row:
            case (object() as value,):
                result.append(str(value))
            case other:
                raise AssertionError(f"Expected 1-column row, got {other!r}")
    return result


def _assert_no_unread_anomalies(provider: str, record_path: Path) -> None:
    rows: list[FileRow] = []
    offset = 0
    for raw_line in record_path.read_text(encoding="utf-8").splitlines(keepends=True):
        raw_bytes = raw_line.encode("utf-8")
        end = offset + len(raw_bytes)
        if raw_line.strip():
            parsed = object_of(json.loads, raw_line)
            if is_object_dict(parsed):
                rows.append(FileRow(offset=offset, end=end, row=parsed))
        offset = end
    captured: list[str] = []
    sink_id = logger.add(
        lambda msg: captured.append(str(msg)),
        filter=lambda record: (
            object_mapping(record["extra"]).get("event") == "harness_record_row_unread"
        ),
    )
    try:
        unread = UnreadRows()
        parser = ClaudeEntryParser(unread) if provider == "claude" else CodexEntryParser(unread)
        _ = parser.entries(rows)
    finally:
        logger.remove(sink_id)
    assert captured == [], f"Unexpected UnreadRows anomalies: {captured}"


def _apply_observations(
    conn: sqlite3.Connection,
    source: ExternalRecordSource,
    observations: tuple[TurnObservation, ...],
) -> None:
    profile = RecordProfile(
        harness=source.harness,
        provider_home=source.provider_home,
        workspace=source.workspace,
        fallback_model="golden-fault-model",
    )
    for observation in observations:
        batch = RecordAnalysisBatch(load_record_analysis)
        stored = read_projected_turn(conn, observation.turn_key) or observed_turn(observation)
        input_key = observation.input_keys[0] if observation.input_keys else None

        def _read_evidence(
            cur_stored: ProjectedTurn = stored,
            cur_key: str | None = input_key,
            cur_batch: RecordAnalysisBatch = batch,
        ) -> TurnEvidencePlan:
            return external_evidence(
                profile,
                cur_stored,
                cur_key,
                analyses=cur_batch,
                input_keys=lambda: record_input_keys(conn),
            )

        evidence = plan_turn_evidence(stored, _read_evidence)
        _ = write_projection(conn, observation, evidence, now=_NOW)


def _snapshot_db(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT item_id, kind, status, payload, source FROM timeline_items ORDER BY seq"
    ).fetchall()


def _assert_projected_turn_invariants(
    conn: sqlite3.Connection,
    observation: TurnObservation,
    *,
    expected_status: ProjectedTurnStatus,
    expected_inbox_id: int | None,
    failure_substring: str | None,
) -> None:
    stored = read_projected_turn(conn, observation.turn_key)
    assert stored is not None
    assert stored.status is expected_status
    if stored.status is ProjectedTurnStatus.FAILED:
        assert stored.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
        assert stored.failure_detail is not None and stored.failure_detail.strip()
        if failure_substring is not None:
            assert failure_substring in stored.failure_detail
    if expected_inbox_id is not None:
        assert read_projected_turn_inputs(conn, observation.turn_key) == (expected_inbox_id,)


def _assert_timeline_uniqueness(conn: sqlite3.Connection) -> None:
    gap_count = object_of(
        conn.execute("SELECT COUNT(*) FROM timeline_items WHERE source = 'projection_gap'").fetchone
    )
    assert gap_count == (0,)
    item_ids = _first_strings(conn, "SELECT item_id FROM timeline_items ORDER BY seq")
    assert len(item_ids) == len(set(item_ids)), f"Duplicate item_ids: {item_ids}"


def _reconcile_matrix_turn(
    conn: sqlite3.Connection,
    source: ExternalRecordSource,
    session_id: str,
    *,
    expected_statuses: tuple[ProjectedTurnStatus, ...],
    expected_origins: tuple[str, ...] = (),
    writer_alive: bool = False,
    failure_substring: str | None = None,
    inbox_ids: tuple[int, ...] = (),
) -> tuple[TurnObservation, ...]:
    keys = record_input_keys(conn)
    scan = scan_external_record(source, session_id, keys, now=_NOW, writer_alive=writer_alive)
    for gap in scan.gaps:
        record_projection_gap(conn, gap)
    assert not scan.gaps, f"Unexpected projection gaps: {scan.gaps}"
    assert tuple(turn.status for turn in scan.turns) == expected_statuses
    if expected_origins:
        assert tuple(turn.origin for turn in scan.turns) == expected_origins

    _apply_observations(conn, source, scan.turns)
    _assert_timeline_uniqueness(conn)
    for idx, observation in enumerate(scan.turns):
        _assert_projected_turn_invariants(
            conn,
            observation,
            expected_status=expected_statuses[idx],
            expected_inbox_id=inbox_ids[idx] if idx < len(inbox_ids) else None,
            failure_substring=failure_substring,
        )

    first_items = _snapshot_db(conn)
    first_turns = [read_projected_turn(conn, obs.turn_key) for obs in scan.turns]
    _apply_observations(conn, source, scan.turns)
    assert _snapshot_db(conn) == first_items
    assert [read_projected_turn(conn, obs.turn_key) for obs in scan.turns] == first_turns
    return scan.turns


def _assistant_visibilities(conn: sqlite3.Connection) -> list[tuple[bool, str]]:
    store = TimelineStoreV4()
    ids = _first_strings(
        conn, "SELECT item_id FROM timeline_items WHERE kind = 'assistant_message' ORDER BY seq"
    )
    results: list[tuple[bool, str]] = []
    for item_id in ids:
        item = store.get_item(conn, item_id)
        if item is not None:
            vis = evaluate_assistant_visibility(item)
            results.append((vis.user_facing, vis.display_text))
    return results


def _rewrite_claude_fixture(fixture_dir: Path, target: Path, op_id: str) -> str:
    rows = _load_jsonl(fixture_dir / "record.jsonl")
    first_uuid = str(rows[0]["uuid"])
    session_id = str(rows[0]["sessionId"])
    opening_uuid = key_uuid(op_id)
    lines = [json.dumps(row).replace(first_uuid, opening_uuid) for row in rows]
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return session_id


@pytest.mark.parametrize(
    ("scenario", "prompt", "expected_status", "failure_substring"),
    [
        ("multi_block_thinking", "Summarize check.", ProjectedTurnStatus.COMPLETED, None),
        ("parallel_tool_error_recovery", "Run parallel.", ProjectedTurnStatus.COMPLETED, None),
        ("api_error_429_transient", "Transient 429.", ProjectedTurnStatus.COMPLETED, None),
        ("mid_stream_tcp_reset", "Reset test.", ProjectedTurnStatus.COMPLETED, None),
        (
            "control_char_prompt",
            "Check control\x08\x08char\x07handling.",
            ProjectedTurnStatus.COMPLETED,
            None,
        ),
        ("api_error_400_terminal", "Trigger 400.", ProjectedTurnStatus.FAILED, "400"),
        (
            "api_error_529_overloaded_mid_session",
            "Mid-session 529.",
            ProjectedTurnStatus.FAILED,
            "overloaded_error (HTTP 529)",
        ),
        ("context_compaction_resume", "Compact and resume.", ProjectedTurnStatus.COMPLETED, None),
    ],
)
def test_claude_fault_matrix_in_real_agent_db(
    tmp_path: Path,
    scenario: str,
    prompt: str,
    expected_status: ProjectedTurnStatus,
    failure_substring: str | None,
) -> None:
    fixture_dir = _FIXTURE_ROOT / "claude" / scenario
    conn = _open_db(tmp_path)
    inbox_id, op_id = _seed_input(conn, f"cl-fm-{scenario}", prompt, Harness.CLAUDE_CODE)
    claude_home = tmp_path / ".claude"
    workspace = tmp_path / "work"
    claude_home.mkdir()
    workspace.mkdir()
    record_path = project_record_path(claude_home, workspace, _CLAUDE_SESSION)
    session_id = _rewrite_claude_fixture(fixture_dir, record_path, op_id)
    if session_id != _CLAUDE_SESSION:
        final_path = project_record_path(claude_home, workspace, session_id)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        _ = record_path.rename(final_path)
        record_path = final_path
    _assert_no_unread_anomalies("claude", record_path)

    source = ExternalRecordSource("claude_code", claude_home, workspace)
    (obs,) = _reconcile_matrix_turn(
        conn,
        source,
        session_id,
        expected_statuses=(expected_status,),
        expected_origins=("input",),
        failure_substring=failure_substring,
        inbox_ids=(inbox_id,),
    )
    if scenario == "multi_block_thinking":
        vis = _assistant_visibilities(conn)
        assert any(not shown and "Checking internal note." in text for shown, text in vis)
        assert any(shown and "Synthetic check passed." in text for shown, text in vis)
        stored = read_projected_turn(conn, obs.turn_key)
        assert stored is not None and stored.published is True
        assert stored.reply_item_id is not None
        reply_row = object_of(
            conn.execute(
                "SELECT payload FROM timeline_items WHERE item_id = ?",
                (stored.reply_item_id,),
            ).fetchone
        )
        match reply_row:
            case (object() as reply_payload,):
                assert "Synthetic check passed." in str(reply_payload)
                assert "Checking internal note." not in str(reply_payload)
            case other:
                raise AssertionError(f"Expected 1-column reply row, got {other!r}")
    elif scenario == "parallel_tool_error_recovery":
        tool_count = object_of(
            conn.execute("SELECT COUNT(*) FROM timeline_items WHERE kind = 'tool_call'").fetchone
        )
        assert tool_count == (2,)


def _bind_codex_user_row(row: dict[str, object], op_id: str) -> dict[str, object]:
    payload = row.get("payload")
    if not is_object_dict(payload):
        return row
    # Real `codex exec` 0.180.0 stamps `turn_trigger: "exec"`, whereas `codex app-server`
    # (used in production) stamps `turn_trigger: null` (verified against local 0.180.0 binary).
    if payload.get("type") == "task_started":
        attribution = payload.get("turn_attribution")
        if is_object_dict(attribution) and attribution.get("turn_trigger") == "exec":
            return {
                **row,
                "payload": {
                    **payload,
                    "turn_attribution": {**attribution, "turn_trigger": None},
                },
            }
        return row
    if payload.get("type") != "item_completed":
        return row
    item = payload.get("item")
    if not is_object_dict(item) or item.get("type") != "UserMessage":
        return row
    return {**row, "payload": {**payload, "item": {**item, "client_id": op_id}}}


def _write_codex_fixture(fixture_dir: Path, codex_home: Path, op_id: str) -> tuple[str, Path]:
    rows = _load_jsonl(fixture_dir / "record.jsonl")
    meta_payload = rows[0]["payload"]
    assert is_object_dict(meta_payload)
    session_id = str(meta_payload["id"])
    bound_lines = [json.dumps(_bind_codex_user_row(row, op_id)) for row in rows]
    rollout = codex_home / "sessions/2026/01/01" / f"rollout-2026-01-01T00-00-01-{session_id}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    _ = rollout.write_text("\n".join(bound_lines) + "\n", encoding="utf-8")
    return session_id, rollout


def _check_codex_0180_frame(method: str, params: dict[str, object]) -> str | None:
    if method == "account/rateLimits/updated":
        assert rate_limits_from(params, session_id=_CODEX_SESSION) == [
            RateLimitObserved(
                status="allowed",
                utilization=0.42,
                resets_at=1767229200,
                rate_limit_type="primary",
                session_id=_CODEX_SESSION,
            )
        ]
        return "rate_limit"
    if method == "model/rerouted":
        reroute = model_reroute_from(params)
        assert reroute is not None and reroute.to_model == "gpt-6-safe"
        assert isinstance(ModelRerouted("t-1", "gpt-6", "gpt-6-safe", "capacity"), ModelRerouted)
        return "reroute"
    if method == "item/mcpToolCall/progress":
        progress = mcp_tool_progress_from(params, turn_id="t-1")
        assert progress == ToolProgress(
            turn_id="t-1", tool_use_id="call_lab_01", message="50% done"
        )
        assert is_droppable(progress) is True
        return "progress"
    if method == "model/safetyBuffering/updated":
        assert safety_buffering_from(params).model == "gpt-6-safe"
        return "buffering"
    if method in ("modelProvider/authRecoveryStarted", "modelProvider/authRecoveryCompleted"):
        assert auth_recovery_from(params).provider == "openai"
        return method
    return None


def _verify_codex_0180_notifications(stream_path: Path) -> None:
    seen: set[str] = set()
    for frame in _load_jsonl(stream_path):
        method, params = frame.get("method"), frame.get("params")
        if isinstance(method, str) and is_object_dict(params):
            tag = _check_codex_0180_frame(method, params)
            if tag is not None:
                seen.add(tag)
    assert seen == {
        "rate_limit",
        "reroute",
        "progress",
        "buffering",
        "modelProvider/authRecoveryStarted",
        "modelProvider/authRecoveryCompleted",
    }


@pytest.mark.parametrize(
    ("scenario", "prompt", "expected_status", "failure_substring"),
    [
        ("multi_block_thinking", "Summarize check.", ProjectedTurnStatus.COMPLETED, None),
        ("parallel_tool_error_recovery", "Run parallel.", ProjectedTurnStatus.COMPLETED, None),
        ("api_error_429_transient", "Transient 429.", ProjectedTurnStatus.COMPLETED, None),
        ("api_error_429_terminal", "Terminal 429.", ProjectedTurnStatus.FAILED, "429"),
        ("mid_stream_tcp_reset", "Reset test.", ProjectedTurnStatus.COMPLETED, None),
        (
            "control_char_prompt",
            "Check control\x08\x08char\x07handling.",
            ProjectedTurnStatus.COMPLETED,
            None,
        ),
        ("context_compaction_resume", "Compact and resume.", ProjectedTurnStatus.COMPLETED, None),
        (
            "interleaved_notifications_0180",
            "MCP notifications.",
            ProjectedTurnStatus.COMPLETED,
            None,
        ),
    ],
)
def test_codex_fault_matrix_in_real_agent_db(
    tmp_path: Path,
    scenario: str,
    prompt: str,
    expected_status: ProjectedTurnStatus,
    failure_substring: str | None,
) -> None:
    fixture_dir = _FIXTURE_ROOT / "codex" / scenario
    conn = _open_db(tmp_path)
    inbox_id, op_id = _seed_input(conn, f"cx-fm-{scenario}", prompt, Harness.CODEX)
    codex_home = tmp_path / ".codex"
    session_id, rollout = _write_codex_fixture(fixture_dir, codex_home, op_id)
    _assert_no_unread_anomalies("codex", rollout)
    if scenario == "interleaved_notifications_0180":
        _verify_codex_0180_notifications(fixture_dir / "stream.jsonl")

    source = ExternalRecordSource("codex", codex_home)
    _ = _reconcile_matrix_turn(
        conn,
        source,
        session_id,
        expected_statuses=(expected_status,),
        expected_origins=("input",),
        failure_substring=failure_substring,
        inbox_ids=(inbox_id,),
    )
    if scenario == "parallel_tool_error_recovery":
        tool_count = object_of(
            conn.execute("SELECT COUNT(*) FROM timeline_items WHERE kind = 'tool_call'").fetchone
        )
        assert tool_count == (2,)


def _write_agy_session(
    agy_home: Path,
    rows: list[dict[str, object]],
    op_ids: list[str],
    *,
    raw_prompts: list[str],
    strip_control_bytes: bool,
    corrupt_after_index: int | None = None,
    corrupt_tail_line: str | None = None,
    unterminated_tail_prefix: str | None = None,
) -> Path:
    full_path = transcript_paths(_AGY_SESSION, home=agy_home)[0]
    full_path.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[bytes] = []
    offsets: list[int] = []
    cursor = 0
    for idx, row in enumerate(rows):
        if corrupt_tail_line is not None and corrupt_after_index == idx:
            bad = (corrupt_tail_line + "\n").encode("utf-8")
            chunks.append(bad)
            cursor += len(bad)
        encoded = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        offsets.append(cursor)
        chunks.append(encoded)
        cursor += len(encoded)
    if unterminated_tail_prefix is not None:
        chunks.append(unterminated_tail_prefix.encode("utf-8"))
    _ = full_path.write_bytes(b"".join(chunks))

    ledger = inputs_path(full_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    user_indices = [idx for idx, row in enumerate(rows) if row.get("type") == "USER_INPUT"]
    for pos, (row_idx, op_id) in enumerate(zip(user_indices, op_ids, strict=True)):
        row = rows[row_idx]
        if strip_control_bytes:
            sent_text = _STRIPPED_CONTROL_CHARS.sub("", raw_prompts[pos])
        else:
            body = request_body(str(row["content"]))
            assert body is not None
            sent_text = body
        offset = offsets[row_idx]
        record_sent_input(
            ledger, key=op_id, min_offset=0, text_sha256=text_sha256(sent_text), image_count=0
        )
        record_bound_inputs(ledger, {offset: BoundInput(op_id, offset, input_row_digest(row))})
    return full_path


def _check_agy_special_scenario(
    scenario: str,
    conn: sqlite3.Connection,
    turns: tuple[TurnObservation, ...],
) -> None:
    if scenario == "transient_error_retry_recover":
        stored = read_projected_turn(conn, turns[0].turn_key)
        assert stored is not None and stored.failure_detail is None
    elif scenario == "visibility_split_and_non_human_wake":
        vis = _assistant_visibilities(conn)
        assert any(not shown and "Internal reasoning note." in text for shown, text in vis)
        assert any(shown and "Visible user answer." in text for shown, text in vis)


def _status_tuple(raw: object) -> tuple[ProjectedTurnStatus, ...]:
    assert is_object_list(raw)
    return tuple(ProjectedTurnStatus(str(item)) for item in raw)


def _string_tuple(raw: object) -> tuple[str, ...]:
    assert is_object_list(raw)
    return tuple(str(item) for item in raw)


@pytest.mark.parametrize(
    ("scenario", "failure_substring"),
    [
        ("transient_error_retry_recover", None),
        ("terminal_planner_failure_blank_error", "FAILED"),
        ("terminal_error_exhausted_retries", "attempt 8"),
        ("subagent_timer_crash_tail", None),
        ("corrupt_final_jsonl_restart_recovery", None),
        ("control_char_prompt_roundtrip", None),
        ("visibility_split_and_non_human_wake", None),
    ],
)
def test_antigravity_fault_matrix_in_real_agent_db(
    tmp_path: Path, scenario: str, failure_substring: str | None
) -> None:
    fixture_dir = _FIXTURE_ROOT / "antigravity" / scenario
    meta = object_of(json.loads, (fixture_dir / "source.json").read_text(encoding="utf-8"))
    assert is_object_dict(meta)
    raw_prompts = list(_string_tuple(meta["prompts"]))
    rows = [
        entry["row"]
        for entry in _load_jsonl(fixture_dir / "record.jsonl")
        if is_object_dict(entry["row"])
    ]
    conn = _open_db(tmp_path)
    seeded = [
        _seed_input(conn, f"agy-fm-{scenario}-{idx}", text, Harness.ANTIGRAVITY)
        for idx, text in enumerate(raw_prompts)
    ]
    inbox_ids = tuple(item[0] for item in seeded)
    op_ids = [item[1] for item in seeded]
    agy_home = tmp_path / ".gemini"
    source = ExternalRecordSource("antigravity", agy_home)

    if scenario == "corrupt_final_jsonl_restart_recovery":
        first_path = _write_agy_session(
            agy_home,
            rows[:2],
            op_ids[:1],
            raw_prompts=raw_prompts[:1],
            strip_control_bytes=False,
            unterminated_tail_prefix=str(meta["unterminated_tail_prefix"]),
        )
        _ = _reconcile_matrix_turn(
            conn,
            source,
            _AGY_SESSION,
            expected_statuses=(ProjectedTurnStatus.COMPLETED,),
            expected_origins=("input",),
            inbox_ids=inbox_ids[:1],
        )
        # Simulate clean restart rewrite with a terminated corrupt line between turn 1 and turn 2.
        inputs_path(first_path).unlink()
        _ = _write_agy_session(
            agy_home,
            rows,
            op_ids,
            raw_prompts=raw_prompts,
            strip_control_bytes=False,
            corrupt_after_index=2,
            corrupt_tail_line=str(meta["corrupt_tail_line"]),
        )
    else:
        _ = _write_agy_session(
            agy_home,
            rows,
            op_ids,
            raw_prompts=raw_prompts,
            strip_control_bytes=bool(meta["strip_control_bytes"]),
        )

    turns = _reconcile_matrix_turn(
        conn,
        source,
        _AGY_SESSION,
        expected_statuses=_status_tuple(meta["expected_statuses"]),
        expected_origins=_string_tuple(meta["expected_origins"]),
        writer_alive=bool(meta["writer_alive"]),
        failure_substring=failure_substring,
        inbox_ids=inbox_ids,
    )
    _check_agy_special_scenario(scenario, conn, turns)


def test_fault_matrix_covers_at_least_20_scenarios_and_stays_under_size_budget() -> None:
    providers = ("claude", "codex", "antigravity")
    counts = {
        provider: sum(1 for p in (_FIXTURE_ROOT / provider).iterdir() if p.is_dir())
        for provider in providers
    }
    assert sum(counts.values()) >= 20, counts
    total_bytes = sum(p.stat().st_size for p in _FIXTURE_ROOT.rglob("*") if p.is_file())
    assert total_bytes < 200 * 1024, f"Fixture corpus grew too large: {total_bytes} bytes"
    for directory in (_FIXTURE_ROOT, *(_p for _p in _FIXTURE_ROOT.rglob("*") if _p.is_dir())):
        assert len(list(directory.iterdir())) <= 20
