from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.harness.arp.jsonl import CommittedTurn, TurnRef
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.harness.claude.delivery import key_uuid
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
    observe_meiva_turn,
    result_turn_key,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import observed_turn
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
    read_projected_turn_for_inbox,
    write_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.tests.record_projection import store_scan

from .projection_fixture import (
    AGY_SESSION,
    CLAUDE_SESSION,
    NOW,
    agy_input_row,
    agy_planner_row,
    bind_agy,
    claude_record,
    database,
    fact,
)


@pytest.mark.parametrize(
    ("stop_reason", "status"),
    [
        ("refusal", "refused"),
        ("permission_denied", "permission_denied"),
        ("max_tokens", "limit_reached"),
    ],
)
def test_agy_record_provider_status_maps_to_the_closed_projection_field(
    tmp_path: Path, stop_reason: str, status: str
) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    inbox_id, operation_id = fact(conn, f"agy-status-{stop_reason}", "hello")
    prompt = agy_input_row(operation_id, "hello")
    planner = agy_planner_row("MEIVA_DISPLAY_TO_USER\nstatus reply")
    planner["stop_reason"] = stop_reason
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, planner)), encoding="utf-8"
    )
    bind_agy(path, [(prompt, 0, operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = store_scan(conn, source, AGY_SESSION, now=NOW)
    assert follow.written == (f"antigravity:{AGY_SESSION}:agy:0",)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    assert stored.result.provider_status == status
    assert stored.provider_status == status


@pytest.mark.parametrize(
    ("planner_extra", "expected"),
    [
        ({"status": "ERROR", "error": "upstream quota"}, "upstream quota"),
        ({"status": "FAILED"}, "Antigravity PLANNER_RESPONSE ended with status FAILED"),
    ],
)
def test_agy_failed_planner_response_records_nonempty_failure_detail(
    tmp_path: Path, planner_extra: dict[str, object], expected: str
) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    inbox_id, operation_id = fact(conn, "agy-planner-fail", "hello")
    prompt = agy_input_row(operation_id, "hello")
    planner = {**agy_planner_row("", step=1), **planner_extra}
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, planner)), encoding="utf-8"
    )
    bind_agy(path, [(prompt, 0, operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    _ = store_scan(conn, source, AGY_SESSION, now=NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.status is ProjectedTurnStatus.FAILED
    assert stored.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert stored.failure_detail == expected


def test_agy_error_message_without_text_records_nonempty_failure_detail(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    inbox_id, operation_id = fact(conn, "agy-empty-err", "hello")
    prompt = agy_input_row(operation_id, "hello")
    err_row: dict[str, object] = {
        "step_index": 1,
        "type": "ERROR_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "error": "   ",
        "created_at": NOW.isoformat(),
    }
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, err_row)), encoding="utf-8"
    )
    bind_agy(path, [(prompt, 0, operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    _ = store_scan(conn, source, AGY_SESSION, now=NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.status is ProjectedTurnStatus.FAILED
    assert stored.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert stored.failure_detail == "Antigravity ERROR_MESSAGE without error text (status=DONE)"


def test_claude_api_error_preserves_detail_for_empty_content_and_offset_lookup(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    workspace.mkdir()
    conn = database()
    inbox_id, operation_id = fact(conn, "claude-api-err", "hi")
    prompt_row: dict[str, object] = {
        "type": "user",
        "uuid": key_uuid(operation_id),
        "sessionId": CLAUDE_SESSION,
        "isSidechain": False,
        "timestamp": NOW.isoformat(),
        "message": {"role": "user", "content": "hi"},
    }
    api_err_row: dict[str, object] = {
        "type": "assistant",
        "uuid": str(UUID(int=100)),
        "sessionId": CLAUDE_SESSION,
        "isSidechain": False,
        "isApiErrorMessage": True,
        "apiErrorStatus": 429,
        "error": "rate_limit",
        "timestamp": NOW.isoformat(),
        "message": {
            "id": str(UUID(int=101)),
            "model": "<synthetic>",
            "role": "assistant",
            "content": [{"type": "text", "text": "   "}],
        },
    }
    _ = claude_record(home, workspace, [prompt_row, api_err_row])
    source = ExternalRecordSource("claude_code", home, workspace)
    _ = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.status is ProjectedTurnStatus.FAILED
    assert stored.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert stored.failure_detail == "rate_limit (HTTP 429)"


def test_observe_meiva_turn_and_observed_turn_fill_provider_failed_detail() -> None:
    committed = CommittedTurn(
        ref=TurnRef(session_id="sess-1", turn_id="turn-1", checkpoint_id="ckpt-1"),
        status="failed",
        started_at=NOW,
        ended_at=NOW,
        inputs=(),
        reply=None,
        items=(),
        context=None,
    )
    obs = observe_meiva_turn(committed)
    assert obs.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert obs.failure_detail is not None and obs.failure_detail.strip()
    assert "meiva" in obs.failure_detail

    blank_obs = TurnObservation(
        ProjectedTurnResult(harness="codex", session_id="sess-2", provider_turn_id="t-2"),
        ProjectedTurnStatus.FAILED,
        origin="harness",
        failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
        failure_detail="   ",
    )
    projected = observed_turn(blank_obs)
    assert projected.failure_detail is not None and projected.failure_detail.strip()
    assert "codex" in projected.failure_detail


def test_projection_store_writes_nonempty_detail_and_reads_legacy_null_rows() -> None:
    conn = database()
    result = ProjectedTurnResult(
        harness="antigravity", session_id=AGY_SESSION, provider_turn_id="agy:0"
    )
    turn_key = result_turn_key(result)
    written = write_projected_turn(
        conn,
        ProjectedTurn(
            turn_key=turn_key,
            status=ProjectedTurnStatus.FAILED,
            result=result,
            failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
            failure_detail=None,
            started_at=NOW.isoformat(),
            ended_at=NOW.isoformat(),
            origin="harness",
        ),
    )
    assert written.failure_detail is not None and "antigravity" in written.failure_detail
    reloaded = read_projected_turn(conn, turn_key)
    assert reloaded is not None and reloaded.failure_detail == written.failure_detail

    legacy_result = ProjectedTurnResult(
        harness="claude_code", session_id=CLAUDE_SESSION, provider_turn_id="legacy-0"
    )
    legacy_key = result_turn_key(legacy_result)
    _ = conn.execute(
        """INSERT INTO host_projected_turns (
            turn_key, origin, status, result_json, reply_item_id, failure_reason,
            failure_detail, started_at, ended_at, projection_version
        ) VALUES (?, 'harness', 'failed', ?, NULL, 'provider_failed', NULL, ?, ?, 2)""",
        (legacy_key, legacy_result.model_dump_json(), NOW.isoformat(), NOW.isoformat()),
    )
    legacy = read_projected_turn(conn, legacy_key)
    assert legacy is not None
    assert legacy.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert legacy.failure_detail is None

    # Rescanning the historical NULL row with a newly synthesized fallback does not raise.
    rescanned = write_projected_turn(
        conn,
        ProjectedTurn(
            turn_key=legacy_key,
            status=ProjectedTurnStatus.FAILED,
            result=legacy_result,
            failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
            failure_detail="Provider reported a failed turn without error details (claude_code)",
            started_at=NOW.isoformat(),
            ended_at=NOW.isoformat(),
            origin="harness",
        ),
    )
    assert rescanned.failure_detail is None

    # Mutating a non-null failure_detail on a closed turn is still rejected.
    with pytest.raises(ValueError, match="immutable"):
        _ = write_projected_turn(
            conn,
            ProjectedTurn(
                turn_key=turn_key,
                status=ProjectedTurnStatus.FAILED,
                result=result,
                failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
                failure_detail="different error",
                started_at=NOW.isoformat(),
                ended_at=NOW.isoformat(),
                origin="harness",
            ),
        )
