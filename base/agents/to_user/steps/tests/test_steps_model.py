from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from base.agents.to_user.steps.model import (
    EMPTY_STEPS,
    AgentStep,
    AgentSteps,
    FocusSteerDecisionInput,
    merge_step_timestamps,
    should_trigger_focus_steer,
)
from base.agents.to_user.steps.owner_store import read_agent_steps, write_agent_steps
from base.agents.to_user.steps.render import steps_context_text
from base.api_contracts.user_delivery import SetStepsRequest, StepItemIn
from base.db.sqlite.write import read_transaction, write_transaction

T0 = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)
T2 = T1 + timedelta(minutes=5)


def test_step_item_in_enforces_blocked_reason_contract() -> None:
    blocked = StepItemIn(title="Wait for CI", status="blocked", blocked_reason="an earlier PR checks")
    assert blocked.blocked_reason == "an earlier PR checks"

    with pytest.raises(ValidationError, match="blocked_reason"):
        _ = StepItemIn(title="Wait for CI", status="blocked")

    with pytest.raises(ValidationError, match="only allowed"):
        _ = StepItemIn(title="Run tests", status="in_progress", blocked_reason="waiting")

    with pytest.raises(ValidationError, match="nonblank"):
        _ = StepItemIn(title="   ", status="pending")


def test_set_steps_request_allows_empty_clear_and_rejects_oversized() -> None:
    assert SetStepsRequest(steps=[]).steps == []
    with pytest.raises(ValidationError):
        _ = SetStepsRequest(
            steps=[StepItemIn(title=f"Step {i}", status="pending") for i in range(31)]
        )


def test_merge_step_timestamps_preserves_unchanged_and_updates_changed() -> None:
    previous = (
        AgentStep(
            title="Inspect logs", status="in_progress", blocked_reason=None, status_changed_at=T0
        ),
        AgentStep(title="Run tests", status="pending", blocked_reason=None, status_changed_at=T0),
    )
    incoming = [
        StepItemIn(title="Inspect logs", status="done"),
        StepItemIn(title="Run tests", status="pending"),
        StepItemIn(title="Wait review", status="blocked", blocked_reason="Needs user sign-off"),
    ]
    merged = merge_step_timestamps(previous, incoming, now=T1)
    assert [s.status_changed_at for s in merged] == [T1, T0, T1]
    assert merged[2].blocked_reason == "Needs user sign-off"


def test_should_trigger_focus_steer_respects_all_gates() -> None:
    active_steps = AgentSteps(
        steps=(
            AgentStep(
                title="Build UI", status="in_progress", blocked_reason=None, status_changed_at=T0
            ),
        ),
        updated_at=T0,
    )
    done_steps = AgentSteps(
        steps=(
            AgentStep(title="Build UI", status="done", blocked_reason=None, status_changed_at=T0),
        ),
        updated_at=T0,
    )
    assert should_trigger_focus_steer(
        FocusSteerDecisionInput(
            is_running=True,
            display_to_user=True,
            is_external_harness=True,
            steps=EMPTY_STEPS,
            now=T1,
            stale_seconds=120.0,
            last_steered_at=None,
            cooldown_seconds=300.0,
        )
    )
    assert not should_trigger_focus_steer(
        FocusSteerDecisionInput(
            is_running=True,
            display_to_user=False,
            is_external_harness=True,
            steps=EMPTY_STEPS,
            now=T1,
            stale_seconds=120.0,
            last_steered_at=None,
            cooldown_seconds=300.0,
        )
    )
    assert not should_trigger_focus_steer(
        FocusSteerDecisionInput(
            is_running=False,
            display_to_user=True,
            is_external_harness=True,
            steps=EMPTY_STEPS,
            now=T1,
            stale_seconds=120.0,
            last_steered_at=None,
            cooldown_seconds=300.0,
        )
    )
    assert not should_trigger_focus_steer(
        FocusSteerDecisionInput(
            is_running=True,
            display_to_user=True,
            is_external_harness=False,
            steps=EMPTY_STEPS,
            now=T1,
            stale_seconds=120.0,
            last_steered_at=None,
            cooldown_seconds=300.0,
        )
    )
    assert not should_trigger_focus_steer(
        FocusSteerDecisionInput(
            is_running=True,
            display_to_user=True,
            is_external_harness=True,
            steps=active_steps,
            now=T0 + timedelta(seconds=30),
            stale_seconds=120.0,
            last_steered_at=None,
            cooldown_seconds=300.0,
        )
    )
    assert should_trigger_focus_steer(
        FocusSteerDecisionInput(
            is_running=True,
            display_to_user=True,
            is_external_harness=True,
            steps=active_steps,
            now=T1,
            stale_seconds=120.0,
            last_steered_at=None,
            cooldown_seconds=300.0,
        )
    )
    assert not should_trigger_focus_steer(
        FocusSteerDecisionInput(
            is_running=True,
            display_to_user=True,
            is_external_harness=True,
            steps=active_steps,
            now=T1,
            stale_seconds=120.0,
            last_steered_at=T1 - timedelta(seconds=60),
            cooldown_seconds=300.0,
        )
    )
    assert not should_trigger_focus_steer(
        FocusSteerDecisionInput(
            is_running=True,
            display_to_user=True,
            is_external_harness=True,
            steps=done_steps,
            now=T1,
            stale_seconds=120.0,
            last_steered_at=None,
            cooldown_seconds=300.0,
        )
    )


def test_steps_context_text_formats_blocked_reason_and_empty() -> None:
    assert steps_context_text(EMPTY_STEPS) == ""
    rendered = steps_context_text(
        AgentSteps(
            steps=(
                AgentStep("Step A", "done", None, T0),
                AgentStep("Step B", "blocked", "Awaiting an earlier PR merge", T1),
            ),
            updated_at=T1,
        )
    )
    assert "[x] (done) Step A" in rendered
    assert "[!] (blocked) Step B — waiting: Awaiting an earlier PR merge" in rendered


def test_owner_store_roundtrip_timestamps_and_clear(tmp_path: Path) -> None:
    db_path = tmp_path / "agent.db"
    with write_transaction(db_path, darwin=False, timeout_s=3) as conn:
        assert read_agent_steps(conn) == EMPTY_STEPS
        first = write_agent_steps(
            conn,
            [
                StepItemIn(title="Plan", status="in_progress"),
                StepItemIn(title="Verify", status="pending"),
            ],
            now=T0,
        )
        assert [step.status_changed_at for step in first.steps] == [T0, T0]
        assert first.updated_at == T0
        assert first.max_visible_items == 6

    with read_transaction(db_path, timeout_s=3) as conn:
        stored = read_agent_steps(conn)
        assert len(stored.steps) == 2
        assert stored.updated_at == T0

    with write_transaction(db_path, darwin=False, timeout_s=3) as conn:
        second = write_agent_steps(
            conn,
            [
                StepItemIn(title="Plan", status="done"),
                StepItemIn(title="Verify", status="pending"),
                StepItemIn(title="Merge", status="blocked", blocked_reason="Waiting CI"),
            ],
            now=T1,
            max_visible_items=4,
        )
        assert [step.status_changed_at for step in second.steps] == [T1, T0, T1]
        assert second.updated_at == T1
        assert second.max_visible_items == 4

    with write_transaction(db_path, darwin=False, timeout_s=3) as conn:
        cleared = write_agent_steps(conn, [], now=T2)
        assert cleared.steps == []
        assert cleared.updated_at == T2

    with read_transaction(db_path, timeout_s=3) as conn:
        assert read_agent_steps(conn) == AgentSteps(steps=(), updated_at=T2)


def test_owner_store_validates_timestamp_and_limit() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        assert read_agent_steps(conn) == EMPTY_STEPS
        with pytest.raises(ValueError, match="timezone-aware"):
            _ = write_agent_steps(conn, [], now=datetime(2026, 12, 15, 9, 0))  # noqa: DTZ001
        with pytest.raises(ValueError, match="at most 30"):
            _ = write_agent_steps(
                conn,
                [StepItemIn(title=f"Step {i}", status="pending") for i in range(31)],
                now=T0,
            )
    finally:
        conn.close()
