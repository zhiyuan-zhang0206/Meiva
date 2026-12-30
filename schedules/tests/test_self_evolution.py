"""Tests for the multi-metric OR built-in self-evolution schedule and pure planner."""

from __future__ import annotations

import json
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from base.api_contracts.harness.values import (
    QuestionAnswer,
    QuestionSpec,
    answer_reply,
    parse_question,
)
from base.host.env.agent_env import HOST_SCHEDULE_SDK_SOCKET_ENV
from mmhr.host.host_bootstrap import LocalHostConnection
from schedules.jobs.self_evolution import self_evolution as job
from schedules.plans.self_evolution.config import (
    SelfEvolutionConfig,
    SelfEvolutionState,
    SelfEvolutionThresholds,
    parse_owner_target,
)
from schedules.plans.self_evolution.planner import (
    ActivitySummary,
    ActivityTotals,
    AgentActivitySummary,
    BatchManifest,
    FailedTurnSample,
    FleetActivityQuery,
    FleetActivitySnapshot,
    HostActivityMetrics,
    TriggerDecision,
    UserMessageRow,
    WaitDecision,
    advance_cursors,
    build_fleet_activity_query,
    evaluate_thresholds,
    is_real_user_message,
    plan_init_cursor,
    plan_round,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OWNER_UUID = "0190a000-0000-7000-8000-000000000042"
_OTHER_UUID = "0190a000-0000-7000-8000-000000000099"


def _row(
    inbox_id: int,
    *,
    host: str = "node-a",
    kind: Literal["user", "question_answer"] = "user",
    text: str = "please fix this",
    received_at: str | None = None,
    label: str | None = "worker",
    operation_key: str | None = None,
    agent: str = _OWNER_UUID,
    after_inline_question: bool = False,
) -> UserMessageRow:
    minute = inbox_id % 60
    hour = (inbox_id // 60) % 24
    ts = received_at or f"2026-12-26T{hour:02d}:{minute:02d}:00+00:00"
    return UserMessageRow(
        host=host,
        agent=agent,
        alias=101 if agent == _OWNER_UUID else 202,
        label=label,
        inbox_id=inbox_id,
        kind=kind,
        principal="user",
        operation_key=operation_key or f"user-send-{inbox_id}",
        received_at=ts,
        text=text,
        after_inline_question=after_inline_question,
    )


def _agent_summary(host: str = "node-a") -> AgentActivitySummary:
    return AgentActivitySummary(
        host=host,
        agent=_OTHER_UUID,
        alias=202,
        label="runner",
        user_messages=1,
        turns=40,
        failed_turns=3,
        active_work_seconds=1800.0,
        model_calls=44,
        tokens_in=100_000,
        tokens_out=20_000,
        cache_read=50_000,
        cost_usd=12.5,
    )


def _failed_sample(host: str = "node-a") -> FailedTurnSample:
    return FailedTurnSample(
        host=host,
        agent=_OTHER_UUID,
        alias=202,
        label="runner",
        turn_key="turn-42",
        status="failed",
        started_at="2026-12-26T07:00:00+00:00",
        ended_at="2026-12-26T07:02:00+00:00",
    )


def _write_config(
    home: Path,
    *,
    owner_agent: str = _OWNER_UUID,
    thresholds: SelfEvolutionThresholds | None = None,
) -> None:
    cfg_dir = home / job.SELF_EVOLUTION_DIR
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = SelfEvolutionConfig(
        owner_agent=owner_agent,
        thresholds=thresholds or SelfEvolutionThresholds(),
    )
    _ = (cfg_dir / job.CONFIG_FILENAME).write_text(cfg.model_dump_json(indent=2), encoding="utf-8")


def _write_state(home: Path, state: SelfEvolutionState) -> None:
    cfg_dir = home / job.SELF_EVOLUTION_DIR
    cfg_dir.mkdir(parents=True, exist_ok=True)
    _ = (cfg_dir / job.STATE_FILENAME).write_text(state.model_dump_json(indent=2), encoding="utf-8")


def test_manifest_registers_self_evolution_builtin() -> None:
    class _Entry(BaseModel):
        name: str
        script: str
        trigger_kind: str
        cron_expr: str | None = None
        timeout_seconds: int | None = None

    class _Manifest(BaseModel):
        builtin_schedules: list[_Entry]

    manifest = _Manifest.model_validate_json(
        (_REPO_ROOT / "schedules" / "manifest.json").read_bytes()
    )
    entries = [item for item in manifest.builtin_schedules if item.name == "self-evolution"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry.script == "jobs/self_evolution/self-evolution-schedule.py"
    assert entry.trigger_kind == "cron"
    assert entry.cron_expr == "0 2,8,14,20 * * *"
    assert entry.timeout_seconds == 300


def test_parse_owner_target_and_exclude_agents() -> None:
    assert parse_owner_target(_OWNER_UUID) == UUID(_OWNER_UUID)
    assert parse_owner_target(" 101 ") == 101
    for bad in ("", "0", "-3", "not-an-agent"):
        with pytest.raises(ValueError, match="owner_agent"):
            _ = parse_owner_target(bad)

    uuid_cfg = SelfEvolutionConfig(owner_agent=_OWNER_UUID)
    alias_cfg = SelfEvolutionConfig(owner_agent="101")
    assert uuid_cfg.exclude_agents() == [_OWNER_UUID]
    assert alias_cfg.exclude_agents() == []


def test_thresholds_require_at_least_one_enabled_dimension_and_accept_int_floats() -> None:
    with pytest.raises(ValidationError, match="at least one"):
        _ = SelfEvolutionThresholds(
            min_user_messages=None,
            min_turns=None,
            min_spawned_agents=None,
            min_cost_usd=None,
            min_output_tokens=None,
            min_active_work_hours=None,
            max_elapsed_hours=None,
        )
    parsed = SelfEvolutionThresholds.model_validate_json(
        json.dumps(
            {
                "min_user_messages": None,
                "min_turns": None,
                "min_spawned_agents": None,
                "min_cost_usd": 800,
                "min_output_tokens": None,
                "min_active_work_hours": 50,
                "max_elapsed_hours": None,
            }
        )
    )
    assert parsed.min_cost_usd == 800.0
    assert parsed.min_active_work_hours == 50.0


def test_is_real_user_message_filters_probes_and_keeps_short_replies() -> None:
    assert is_real_user_message(_row(1, kind="user", text="1")) is True
    assert is_real_user_message(_row(2, kind="question_answer", text="option 2")) is True
    assert is_real_user_message(_row(3, text="   ")) is False
    assert is_real_user_message(_row(4, label="TEST-smoke", text="hello")) is False
    assert is_real_user_message(_row(5, text="<!-- system note -->")) is False
    assert is_real_user_message(_row(6, operation_key="smoke-check-1", text="hi")) is False
    assert is_real_user_message(_row(7, operation_key="probe-health", text="hi")) is False
    assert is_real_user_message(_row(8, operation_key="test-case", text="hi")) is False


def test_evaluate_thresholds_or_semantics_and_single_dimension_disable() -> None:
    only_defaults = SelfEvolutionThresholds()
    multi = evaluate_thresholds(
        only_defaults,
        filtered_user_messages=10,
        totals=ActivityTotals(
            turns=2340,
            spawned_agents=160,
            cost_usd=912.40,
            tokens_out=5_000_000,
            active_work_seconds=52 * 3600.0,
        ),
        observed_at="2026-12-28T00:00:00+00:00",
        window_started_at="2026-12-26T00:00:00+00:00",
    )
    assert multi == (
        "turns: 2340 >= 2000",
        "spawned_agents: 160 >= 150",
        "cost_usd: 912.40 >= 800.00",
        "active_work_hours: 52.00 >= 50.00",
    )

    tokens_only = SelfEvolutionThresholds(
        min_user_messages=None,
        min_turns=None,
        min_spawned_agents=None,
        min_cost_usd=None,
        min_output_tokens=20_000_000,
        min_active_work_hours=None,
        max_elapsed_hours=None,
    )
    assert (
        evaluate_thresholds(
            tokens_only,
            filtered_user_messages=500,
            totals=ActivityTotals(turns=9999, cost_usd=9999.0, tokens_out=19_999_999),
            observed_at="2026-12-30T00:00:00+00:00",
            window_started_at="2026-12-01T00:00:00+00:00",
        )
        == ()
    )
    assert evaluate_thresholds(
        tokens_only,
        filtered_user_messages=0,
        totals=ActivityTotals(tokens_out=20_000_000),
        observed_at="2026-12-26T01:00:00+00:00",
        window_started_at=None,
    ) == ("output_tokens: 20000000 >= 20000000",)


def test_cold_start_and_idle_cluster_never_trigger_on_elapsed_hours(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        thresholds=SelfEvolutionThresholds(
            min_user_messages=300,
            min_turns=2000,
            min_spawned_agents=150,
            min_cost_usd=800.0,
            min_active_work_hours=50.0,
            max_elapsed_hours=24.0,
        ),
    )
    wakes: list[tuple[str, str, str]] = []
    first_snap = FleetActivitySnapshot(
        observed_at="2026-12-26T02:00:00+00:00",
        host_watermarks={"node-a": "2026-12-26T02:00:00+00:00"},
    )
    outcome1 = job.run_round(
        home=tmp_path,
        fetch=lambda _req: first_snap,
        wake=lambda o, p, k: wakes.append((o, p, k)),
    )
    assert outcome1 == "waiting"
    assert wakes == []
    state1 = SelfEvolutionState.model_validate_json(job.state_path(tmp_path).read_bytes())
    assert state1.window_started_at == "2026-12-26T02:00:00+00:00"
    assert state1.host_cursors == {}

    # 48h later with zero activity: still waits!
    idle_later = FleetActivitySnapshot(
        observed_at="2026-12-28T02:00:00+00:00",
        host_watermarks={"node-a": "2026-12-28T02:00:00+00:00"},
    )
    outcome2 = job.run_round(
        home=tmp_path,
        fetch=lambda _req: idle_later,
        wake=lambda o, p, k: wakes.append((o, p, k)),
    )
    assert outcome2 == "waiting"
    assert wakes == []

    # 48h later with 1 turn of activity: wall-clock fallback fires!
    active_later = FleetActivitySnapshot(
        observed_at="2026-12-28T08:00:00+00:00",
        totals=ActivityTotals(turns=1),
        host_watermarks={"node-a": "2026-12-28T08:00:00+00:00"},
    )
    outcome3 = job.run_round(
        home=tmp_path,
        fetch=lambda _req: active_later,
        wake=lambda o, p, k: wakes.append((o, p, k)),
    )
    assert outcome3 == "triggered"
    assert len(wakes) == 1
    assert "elapsed_hours: 54.00 >= 24.00" in wakes[0][1]


def test_advance_cursors_never_advances_offline_or_null_hosts() -> None:
    current = {
        "node-a": "2026-12-25T10:00:00+00:00",
        "node-b": "2026-12-25T10:00:00+00:00",
        "node-c": "2026-12-25T10:00:00+00:00",
    }
    snapshot = FleetActivitySnapshot(
        observed_at="2026-12-26T02:00:00+00:00",
        host_watermarks={
            "node-a": "2026-12-26T01:55:00+00:00",
            "node-b": "2026-12-26T01:59:00+00:00",
            "node-c": None,
            "node-d": "2026-12-26T01:40:00+00:00",
        },
        unavailable_hosts=("node-b",),
    )
    updated = advance_cursors(current, snapshot)
    assert updated == {
        "node-a": "2026-12-26T01:55:00+00:00",
        "node-b": "2026-12-25T10:00:00+00:00",
        "node-c": "2026-12-25T10:00:00+00:00",
        "node-d": "2026-12-26T01:40:00+00:00",
    }


def test_non_message_trigger_writes_three_private_files_and_holds_offline_cursor(
    tmp_path: Path,
) -> None:
    _write_config(
        tmp_path,
        owner_agent="101",
        thresholds=SelfEvolutionThresholds(min_user_messages=300, min_cost_usd=500.0),
    )
    _write_state(
        tmp_path,
        SelfEvolutionState(
            host_cursors={
                "node-a": "2026-12-25T00:00:00+00:00",
                "node-b": "2026-12-25T00:00:00+00:00",
            },
            window_started_at="2026-12-25T00:00:00+00:00",
        ),
    )
    snapshot = FleetActivitySnapshot(
        observed_at="2026-12-26T08:00:00+00:00",
        messages=(),
        metrics_by_host={
            "node-a": HostActivityMetrics(
                turns=900,
                failed_turns=12,
                active_work_seconds=36000.0,
                cost_usd=610.25,
                messages_truncated=False,
            )
        },
        totals=ActivityTotals(
            turns=900,
            failed_turns=12,
            active_work_seconds=36000.0,
            cost_usd=610.25,
        ),
        top_agents=(_agent_summary(),),
        failed_turn_samples=(_failed_sample(),),
        host_watermarks={
            "node-a": "2026-12-26T08:00:00+00:00",
            "node-b": "2026-12-26T08:00:00+00:00",
        },
        unavailable_hosts=("node-b",),
    )
    wakes: list[tuple[str, str, str]] = []
    outcome = job.run_round(
        home=tmp_path,
        fetch=lambda _req: snapshot,
        wake=lambda owner, prompt, key: wakes.append((owner, prompt, key)),
    )
    assert outcome == "triggered"
    assert len(wakes) == 1
    owner, prompt, key = wakes[0]
    assert owner == "101"
    assert key == "self-evolution-batch-20261226T080000Z-r0001"
    assert "cost_usd: 610.25 >= 500.00" in prompt
    assert "user-messages.jsonl" in prompt
    assert "activity-summary.json" in prompt

    target = job.batch_dir(tmp_path, "20261226T080000Z-r0001")
    messages_file = target / job.MESSAGES_FILENAME
    summary_file = target / job.ACTIVITY_SUMMARY_FILENAME
    manifest_file = target / job.MANIFEST_FILENAME
    saved_state_file = job.state_path(tmp_path)

    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert stat.S_IMODE(messages_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(summary_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(manifest_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved_state_file.stat().st_mode) == 0o600
    assert messages_file.read_text(encoding="utf-8") == ""

    summary = ActivitySummary.model_validate_json(summary_file.read_bytes())
    assert summary.triggered_by == ("cost_usd: 610.25 >= 500.00",)
    assert len(summary.top_agents) == 1
    assert len(summary.failed_turn_samples) == 1
    assert summary.unavailable_hosts == ["node-b"]
    manifest = BatchManifest.model_validate_json((target / job.MANIFEST_FILENAME).read_bytes())
    assert summary.peer_activity.coverage == manifest.peer_activity
    assert manifest.peer_activity.method_version == "projected-peer-v2"
    assert summary.peer_activity.turns.idle_rate is None
    assert summary.question_answers.model_dump() == {
        "overall": {"total_answers": 0, "direct_approvals": 0, "direct_approval_rate": None},
        "by_category": {},
    }
    assert summary.inline_approvals is not None
    assert summary.inline_approvals.model_dump() == {
        "overall": {
            "user_messages_after_questions": 0,
            "short_approvals": 0,
            "short_approval_rate": None,
        },
        "by_agent": (),
        "samples": (),
    }
    older_summary = summary.model_dump_json(exclude={"inline_approvals"})
    assert ActivitySummary.model_validate_json(older_summary).inline_approvals is None

    manifest = BatchManifest.model_validate_json(manifest_file.read_bytes())
    assert manifest.message_count == 0
    assert manifest.earliest_received_at is None
    assert manifest.window_started_at_before == "2026-12-25T00:00:00+00:00"
    assert manifest.window_started_at_after == "2026-12-26T08:00:00+00:00"

    saved_state = SelfEvolutionState.model_validate_json(saved_state_file.read_bytes())
    assert saved_state.rounds == 1
    assert saved_state.window_started_at == "2026-12-26T08:00:00+00:00"
    assert saved_state.turns_since_verification == 900
    assert saved_state.host_cursors == {
        "node-a": "2026-12-26T08:00:00+00:00",
        "node-b": "2026-12-25T00:00:00+00:00",
    }


def _question_block(
    question_id: int, title: str, spec: QuestionSpec, answer: QuestionAnswer | None
) -> str:
    reply = "Skipped by the user." if answer is None else answer_reply(spec, answer)
    return f'Re: question #{question_id} "{title}"\n\n{reply}'


def test_batch_writes_direct_approval_counts_per_answered_card(tmp_path: Path) -> None:
    _write_config(tmp_path, thresholds=SelfEvolutionThresholds(min_user_messages=1))
    choice = parse_question(
        {
            "type": "single_select",
            "options": [
                {"id": "hold", "label": "Wait"},
                {
                    "id": "proceed",
                    "label": "Proceed (rEcOmMeNdEd)",
                    "description": "Use the current build.\nComment: in the option description.",
                },
            ],
        }
    )
    multi_choice = parse_question(
        {
            "type": "multi_select",
            "options": [
                {"id": "one", "label": "First (\u63a8\u8350)"},
                {"id": "two", "label": "Second (Recommended)"},
                {"id": "three", "label": "Third"},
            ],
        }
    )
    text = parse_question({"type": "text"})
    selected = QuestionAnswer(option_ids=["proceed"])
    single = _question_block(1, 'Restart the "staging" service?', choice, selected)
    multiple = "\n\n".join(
        (
            _question_block(
                2,
                "\u6e05\u7406\u4e34\u65f6\u6587\u4ef6?",
                multi_choice,
                QuestionAnswer(option_ids=["one"]),
            ),
            _question_block(
                3,
                "Inspect the UI screenshot?\nUse the latest build.",
                choice,
                QuestionAnswer(
                    option_ids=["proceed"], comment="Check mobile too.\n\nKeep the old screenshot."
                ),
            ),
            _question_block(4, "Which name?", choice, QuestionAnswer(option_ids=["hold"])),
            _question_block(
                5, "Start the rollout?", choice, QuestionAnswer(comment="Check first.")
            ),
            _question_block(6, "Delete the old files?", choice, None),
            _question_block(
                7, "Cleanup scope?", multi_choice, QuestionAnswer(option_ids=["one", "three"])
            ),
            _question_block(
                8,
                "Which release preview views?",
                multi_choice,
                QuestionAnswer(option_ids=["two", "one"]),
            ),
            _question_block(9, "Pick a label", text, QuestionAnswer(text="Recommended")),
        )
    )
    snapshot = FleetActivitySnapshot(
        observed_at="2026-12-26T08:00:00+00:00",
        messages=(
            _row(1, kind="question_answer", text=single),
            _row(2, kind="question_answer", text=multiple),
            _row(3, text=single),
            _row(4, kind="question_answer", text=single, operation_key="probe-question"),
        ),
    )

    assert (
        job.run_round(
            home=tmp_path, fetch=lambda _req: snapshot, wake=lambda _owner, _prompt, _key: None
        )
        == "triggered"
    )

    target = job.batch_dir(tmp_path, "20261226T080000Z-r0001")
    raw = (target / job.ACTIVITY_SUMMARY_FILENAME).read_bytes()
    summary = ActivitySummary.model_validate_json(raw)
    assert summary.question_answers.model_dump() == {
        "overall": {"total_answers": 8, "direct_approvals": 3, "direct_approval_rate": 0.375},
        "by_category": {
            "rollout_release_restart": {
                "total_answers": 2,
                "direct_approvals": 1,
                "direct_approval_rate": 0.5,
            },
            "delete_cleanup": {
                "total_answers": 2,
                "direct_approvals": 1,
                "direct_approval_rate": 0.5,
            },
            "ui_screenshot_preview": {
                "total_answers": 2,
                "direct_approvals": 1,
                "direct_approval_rate": 0.5,
            },
            "other": {
                "total_answers": 2,
                "direct_approvals": 0,
                "direct_approval_rate": 0.0,
            },
        },
    }


def test_blank_comment_does_not_prevent_direct_approval() -> None:
    choice = parse_question(
        {
            "type": "single_select",
            "options": [{"id": "proceed", "label": "Proceed (Recommended)"}],
        }
    )
    block = _question_block(1, "Continue?", choice, QuestionAnswer(option_ids=["proceed"]))
    snapshot = FleetActivitySnapshot(
        observed_at="2026-12-26T08:00:00+00:00",
        messages=(_row(1, kind="question_answer", text=f"{block}\nComment: \n  "),),
    )

    decision = plan_round(
        SelfEvolutionConfig(owner_agent=_OWNER_UUID), SelfEvolutionState(), snapshot, force=True
    )

    assert isinstance(decision, TriggerDecision)
    assert decision.activity_summary.question_answers.overall.direct_approval_rate == 1.0


def test_inline_approvals_are_diagnostic_with_content_free_audit_pointers() -> None:
    messages = (
        _row(1, text="\u597d\uff0c\u53ef\u4ee5\u3002", after_inline_question=True),
        _row(2, text="YES, please!", after_inline_question=True),
        _row(3, text="1. Inject it. 2. Add tests.", after_inline_question=True),
        _row(4, text="No, wait.", after_inline_question=True),
        _row(
            5, text="\u597d\u3002\u5148\u505a\u53e6\u4e00\u4e2a\u3002", after_inline_question=True
        ),
        _row(6, text="Go ahead."),
        _row(7, text="\u597d", kind="question_answer", after_inline_question=True),
        _row(8, text="\u597d", operation_key="probe-inline", after_inline_question=True),
        _row(
            9,
            text="\u76f4\u63a5\u8dd1",
            agent=_OTHER_UUID,
            host="node-b",
            after_inline_question=True,
        ),
        _row(10, text="\u597d", label="TEST-inline", after_inline_question=True),
        _row(11, text="Go ahead.\nUse the staging account.", after_inline_question=True),
        _row(12, text="\u597d\uff0c\u8bd5\u8bd5\u770b", after_inline_question=True),
        _row(13, text="\u5168\u90e8\u90fd\u505a\u5440", after_inline_question=True),
    )
    config = SelfEvolutionConfig(owner_agent="1289")
    state = SelfEvolutionState()
    snapshot = FleetActivitySnapshot(
        observed_at="2026-12-26T08:00:00+00:00",
        messages=tuple(reversed(messages)),
    )
    assert isinstance(plan_round(config, state, snapshot), WaitDecision)
    decision = plan_round(config, state, snapshot, force=True)
    assert isinstance(decision, TriggerDecision)
    panel = decision.activity_summary.inline_approvals
    assert panel is not None
    assert panel.overall.model_dump() == {
        "user_messages_after_questions": 9,
        "short_approvals": 5,
        "short_approval_rate": 5 / 9,
    }
    assert [
        (agent.host, agent.agent, agent.counts.short_approvals) for agent in panel.by_agent
    ] == [
        ("node-a", _OWNER_UUID, 4),
        ("node-b", _OTHER_UUID, 1),
    ]
    assert [sample.inbox_id for sample in panel.samples] == [1, 2, 9, 12, 13]
    assert panel.samples[2].model_dump() == {
        "host": "node-b",
        "agent": _OTHER_UUID,
        "alias": 202,
        "label": "worker",
        "inbox_id": 9,
    }

    excluded = plan_round(SelfEvolutionConfig(owner_agent=_OTHER_UUID), state, snapshot, force=True)
    assert isinstance(excluded, TriggerDecision)
    excluded_panel = excluded.activity_summary.inline_approvals
    assert excluded_panel is not None
    assert excluded_panel.overall.user_messages_after_questions == 8
    assert all(sample.agent == _OWNER_UUID for sample in excluded_panel.samples)


def test_run_round_missing_config_exits_cleanly(tmp_path: Path) -> None:
    lines: list[str] = []

    def fail_fetch(_req: FleetActivityQuery) -> FleetActivitySnapshot:
        raise AssertionError("fetch must not run when config is absent")

    def fail_wake(_owner: str, _prompt: str, _key: str) -> None:
        raise AssertionError("wake must not run when config is absent")

    outcome = job.run_round(home=tmp_path, fetch=fail_fetch, wake=fail_wake, printer=lines.append)
    assert outcome == "unconfigured"
    assert "config.json" in lines[0]


def test_run_round_dry_run_force_and_init_cursor(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        thresholds=SelfEvolutionThresholds(min_user_messages=10),
    )
    snapshot = FleetActivitySnapshot(
        observed_at="2026-12-26T14:00:00+00:00",
        messages=(_row(1, host="node-a", text="only one"),),
        totals=ActivityTotals(user_messages=1, turns=2),
        host_watermarks={
            "node-a": "2026-12-26T13:55:00+00:00",
            "node-b": "2026-12-26T13:59:00+00:00",
        },
        unavailable_hosts=("node-b",),
    )
    wakes: list[tuple[str, str, str]] = []

    dry_outcome = job.run_round(
        home=tmp_path,
        fetch=lambda _req: snapshot,
        wake=lambda o, p, k: wakes.append((o, p, k)),
        dry_run=True,
        force=True,
    )
    assert dry_outcome == "dry_run"
    assert wakes == []
    assert not job.state_path(tmp_path).exists()
    assert not (job.self_evolution_root(tmp_path) / job.BATCHES_DIR).exists()

    init_outcome = job.run_round(
        home=tmp_path,
        fetch=lambda _req: snapshot,
        wake=lambda o, p, k: wakes.append((o, p, k)),
        init_cursor=True,
    )
    assert init_outcome == "cursor_initialized"
    assert wakes == []
    baselined = SelfEvolutionState.model_validate_json(job.state_path(tmp_path).read_bytes())
    assert baselined.rounds == 0
    assert baselined.window_started_at == "2026-12-26T14:00:00+00:00"
    assert baselined.host_cursors == {"node-a": "2026-12-26T13:55:00+00:00"}

    # --force on completely idle snapshot still waits.
    idle = FleetActivitySnapshot(
        observed_at="2026-12-26T14:05:00+00:00",
        host_watermarks={"node-a": "2026-12-26T14:05:00+00:00"},
    )
    assert (
        job.run_round(
            home=tmp_path,
            fetch=lambda _req: idle,
            wake=lambda o, p, k: wakes.append((o, p, k)),
            force=True,
        )
        == "waiting"
    )

    force_outcome = job.run_round(
        home=tmp_path,
        fetch=lambda _req: snapshot,
        wake=lambda o, p, k: wakes.append((o, p, k)),
        force=True,
    )
    assert force_outcome == "triggered"
    assert len(wakes) == 1

    with pytest.raises(job.SelfEvolutionError, match="cannot be combined"):
        _ = job.run_round(
            home=tmp_path,
            fetch=lambda _req: snapshot,
            wake=lambda o, p, k: wakes.append((o, p, k)),
            init_cursor=True,
            force=True,
        )


def test_run_round_keeps_state_unchanged_when_wake_fails(tmp_path: Path) -> None:
    _write_config(tmp_path, thresholds=SelfEvolutionThresholds(min_user_messages=1))
    initial = SelfEvolutionState(
        host_cursors={"node-a": "2026-12-25T00:00:00+00:00"},
        window_started_at="2026-12-25T00:00:00+00:00",
    )
    _write_state(tmp_path, initial)
    snapshot = FleetActivitySnapshot(
        observed_at="2026-12-26T20:00:00+00:00",
        messages=(_row(1, host="node-a", text="fix timeout"),),
        totals=ActivityTotals(user_messages=1, turns=1),
        host_watermarks={"node-a": "2026-12-26T19:50:00+00:00"},
    )

    def boom(_owner: str, _prompt: str, _key: str) -> None:
        raise RuntimeError("socket down")

    with pytest.raises(RuntimeError, match="socket down"):
        _ = job.run_round(home=tmp_path, fetch=lambda _req: snapshot, wake=boom)

    after = SelfEvolutionState.model_validate_json(job.state_path(tmp_path).read_bytes())
    assert after == initial


def test_default_fetch_snapshot_matches_fleet_activity_contract(tmp_path: Path) -> None:
    captured: list[tuple[str, FleetActivityQuery]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = FleetActivityQuery.model_validate_json(request.content)
        captured.append((request.url.path, parsed))
        return httpx.Response(
            200,
            json={
                "observed_at": "2026-12-26T02:00:00Z",
                "messages": [_row(1).model_dump(mode="json")],
                "metrics_by_host": {
                    "node-a": {
                        "user_messages": 1,
                        "spawned_agents": 2,
                        "turns": 5,
                        "failed_turns": 1,
                        "active_work_seconds": 120.5,
                        "model_calls": 6,
                        "tokens_in": 1000,
                        "tokens_out": 200,
                        "tokens_reasoning": 50,
                        "cache_read": 300,
                        "cost_usd": 0.42,
                        "messages_truncated": False,
                    }
                },
                "totals": {
                    "user_messages": 1,
                    "spawned_agents": 2,
                    "turns": 5,
                    "failed_turns": 1,
                    "active_work_seconds": 120.5,
                    "model_calls": 6,
                    "tokens_in": 1000,
                    "tokens_out": 200,
                    "tokens_reasoning": 50,
                    "cache_read": 300,
                    "cost_usd": 0.42,
                },
                "top_agents": [_agent_summary().model_dump(mode="json")],
                "failed_turn_samples": [_failed_sample().model_dump(mode="json")],
                "host_watermarks": {"node-a": "2026-12-26T02:00:00Z"},
                "unavailable_hosts": [],
            },
        )

    token = tmp_path / "meiva.token"
    _ = token.write_text("x" * 32, encoding="utf-8")

    def fake_discover(env: Mapping[str, str], *, user_home: Path) -> LocalHostConnection:
        assert env == {}
        assert user_home == tmp_path
        return LocalHostConnection(token_file=token, browser_port=18281)

    def fake_open(_conn: LocalHostConnection) -> httpx.Client:
        return httpx.Client(
            base_url="http://127.0.0.1:18281", transport=httpx.MockTransport(handler)
        )

    cfg = SelfEvolutionConfig(owner_agent=_OWNER_UUID)
    state = SelfEvolutionState(host_cursors={"node-a": "2026-12-25T00:00:00+00:00"})
    snap = job.default_fetch_snapshot(
        {},
        account_home=tmp_path,
        request=build_fleet_activity_query(cfg, state),
        discover=fake_discover,
        open_client=fake_open,
    )
    assert snap.totals.cost_usd == 0.42
    assert snap.host_watermarks == {"node-a": "2026-12-26T02:00:00Z"}
    assert captured == [
        (
            "/api/fleet/activity",
            FleetActivityQuery(
                since=None,
                since_by_host={"node-a": "2026-12-25T00:00:00+00:00"},
                exclude_agents=(_OWNER_UUID,),
                include_messages=True,
                include_peer_activity=True,
                peer_exclude_agent=_OWNER_UUID,
                limit_per_host=5000,
                top_agents_limit=20,
                failed_turns_limit=20,
            ),
        )
    ]


def test_default_wake_agent_uses_schedule_socket_when_present() -> None:
    calls: list[tuple[str, int | UUID, str, str]] = []

    class FakeScheduleClient:
        def __init__(self, socket_path: Path) -> None:
            self.socket_path = str(socket_path)

        def send_from_schedule(
            self, target: int | UUID, content: str, *, operation_key: str
        ) -> None:
            calls.append((self.socket_path, target, content, operation_key))

    job.default_wake_agent(
        "101",
        "batch ready",
        "self-evolution-batch-1",
        env={HOST_SCHEDULE_SDK_SOCKET_ENV: "/tmp/sched.sock"},
        schedule_client=FakeScheduleClient,
    )
    assert calls == [("/tmp/sched.sock", 101, "batch ready", "self-evolution-batch-1")]


def test_discover_host_connection_reads_strict_host_json_and_token(tmp_path: Path) -> None:
    host_dir = tmp_path / "host"
    host_dir.mkdir(mode=0o700)
    token_file = host_dir / "meiva.token"
    _ = token_file.write_text("a" * 40, encoding="utf-8")
    token_file.chmod(0o600)
    _ = (host_dir / "host.json").write_text(
        json.dumps(
            {
                "deploy": {
                    "python_bin": "/usr/bin/python3",
                    "uv_bin": "/usr/bin/uv",
                    "host_label": "test-host",
                    "browser_port": 18299,
                    "host": {"browser_session_db": str(host_dir / "browser.db")},
                }
            }
        ),
        encoding="utf-8",
    )
    connection = job.discover_host_connection(
        {"MEIVA_NODE_HOME": str(host_dir)}, user_home=tmp_path
    )
    assert connection == LocalHostConnection(token_file=token_file, browser_port=18299)


def test_plan_round_sets_triggered_by_and_plan_init_cursor_preserves_counts() -> None:
    cfg = SelfEvolutionConfig(
        owner_agent=_OWNER_UUID,
        thresholds=SelfEvolutionThresholds(min_user_messages=2, min_turns=5),
    )
    state = SelfEvolutionState(
        host_cursors={"node-a": "2026-12-25T00:00:00+00:00", "node-b": "2026-12-25T00:00:00+00:00"},
        window_started_at="2026-12-25T00:00:00+00:00",
        last_batch_id="prev",
        rounds=3,
        messages_since_verification=120,
        turns_since_verification=400,
    )
    snap = FleetActivitySnapshot(
        observed_at="2026-12-26T02:00:00+00:00",
        messages=(_row(1),),
        totals=ActivityTotals(user_messages=1, turns=5),
        host_watermarks={
            "node-a": "2026-12-26T01:00:00+00:00",
            "node-b": "2026-12-26T01:30:00+00:00",
        },
        unavailable_hosts=("node-b",),
    )
    baselined = plan_init_cursor(state, snap)
    assert baselined.rounds == 3
    assert baselined.window_started_at == "2026-12-26T02:00:00+00:00"
    assert baselined.host_cursors == {
        "node-a": "2026-12-26T01:00:00+00:00",
        "node-b": "2026-12-25T00:00:00+00:00",
    }

    decision = plan_round(cfg, state, snap)
    assert isinstance(decision, TriggerDecision)
    assert decision.triggered_by == ("turns: 5 >= 5",)
    assert decision.next_state.rounds == 4
    assert decision.next_state.messages_since_verification == 121
    assert decision.next_state.turns_since_verification == 405

    wait_decision = plan_round(
        SelfEvolutionConfig(owner_agent=_OWNER_UUID),
        SelfEvolutionState(),
        FleetActivitySnapshot(observed_at="2026-12-26T02:00:00+00:00"),
    )
    assert isinstance(wait_decision, WaitDecision)
    assert wait_decision.initialize_window_to == "2026-12-26T02:00:00+00:00"
