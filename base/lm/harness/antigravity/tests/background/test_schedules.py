from __future__ import annotations

from base.lm.harness.antigravity.background import (
    UNBOUNDED_SCHEDULE_SECONDS,
    Schedules,
    parent_schedule_tasks,
)
from base.lm.harness.session import BackgroundKind

NOW = 1_794_329_400.0


# meiva:note
# No recording of the `schedule` tool's parameters exists; the parameter name `DurationSeconds` is the
# one the CLI's changelog names, and everything else about the call is treated as opaque.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
def _scheduled(params: dict[str, object], *, is_error: bool = False) -> Schedules:
    work = Schedules().tool_used("s1", "schedule", params)
    return work.tool_returned("s1", is_error=is_error, now=NOW)


def test_a_successful_schedule_call_is_pending_for_a_day_when_it_names_no_duration() -> None:
    work = _scheduled({"Cron": "*/5 * * * *", "Prompt": "check CI"})
    [item] = work.pending_at(NOW)
    assert item.kind is BackgroundKind.SCHEDULE
    assert "check CI" in item.description
    assert work.pending_at(NOW + UNBOUNDED_SCHEDULE_SECONDS - 1)
    assert not work.pending_at(NOW + UNBOUNDED_SCHEDULE_SECONDS + 1)


def test_a_timer_with_a_duration_adds_nothing_after_its_blocking_call_returns() -> None:
    for value in (120, "120"):
        work = _scheduled({"DurationSeconds": value, "Prompt": "ping"})
        assert not work.pending_at(NOW)


def test_detached_timer_keeps_the_process_after_due_and_through_its_reply() -> None:
    work = Schedules(reply_wait_seconds=30).tool_used(
        "timer",
        "schedule",
        {"DurationSeconds": 5, "Prompt": "ping"},
        turn_id="turn",
        monotonic_now=100,
    )
    work = work.finish_turn("turn", now=NOW, monotonic_now=100)
    assert work.reply_deadline(NOW + 4) is None
    assert work.reply_deadline(NOW + 5) == NOW + 35
    assert work.pending_at(NOW + 6)

    work = work.tool_returned("timer", is_error=False, now=NOW + 8)
    assert work.pending_at(NOW + 14)
    assert work.reply_deadline(NOW + 14) == NOW + 38
    assert work.reply_finished("session/task-1", "unrelated", now=NOW + 14) is work
    work = work.reply_finished("session/task-2", "ping", now=NOW + 14)
    assert not work.pending_at(NOW + 14)
    assert work.reply_deadline(NOW + 14) is None


def test_expiring_one_detached_timer_keeps_other_timers_and_ignores_its_late_completion() -> None:
    work = Schedules()
    for tool_id, duration in (("expired", 5), ("live", 60)):
        work = work.tool_used(
            tool_id,
            "schedule",
            {"DurationSeconds": duration, "Prompt": tool_id},
            turn_id="turn",
            monotonic_now=100,
        )
    work = work.finish_turn("turn", now=NOW, monotonic_now=100)

    remaining, expired = work.expire_replies(NOW + 35)
    assert expired == 1
    assert remaining.has_detached and remaining.reply_deadline(NOW + 35) is None
    [item] = remaining.pending_at(NOW + 35)
    assert item.until == NOW + 90
    assert remaining.tool_returned("expired", is_error=False, now=NOW + 40) is remaining
    assert remaining.expire_replies(NOW + 40) == (remaining, 0)


def test_late_reply_for_an_expired_timer_does_not_clear_a_new_timer_with_the_same_prompt() -> None:
    work = Schedules().tool_used(
        "old", "schedule", {"DurationSeconds": 5, "Prompt": "ping"}, turn_id="a", monotonic_now=0
    )
    work = work.finish_turn("a", now=NOW, monotonic_now=0)
    work, expired = work.expire_replies(NOW + 35)
    assert expired == 1
    work = work.tool_used(
        "new", "schedule", {"DurationSeconds": 600, "Prompt": "ping"}, turn_id="b", monotonic_now=40
    ).finish_turn("b", now=NOW + 40, monotonic_now=40)
    original_work = work.pending_at(NOW + 45)
    seen = work.reply_finished("conv/task-1", "ping", now=NOW + 45)
    assert seen.pending_at(NOW + 45) == original_work

    anonymous = work.tool_returned("new", is_error=False, now=NOW + 640)
    assert anonymous.reply_finished("conv/task-1", "ping", now=NOW + 641) is anonymous
    work = work.tool_returned("new", is_error=False, now=NOW + 640, content="task id: conv/task-2")
    seen = work.reply_finished("conv/task-1", "ping", now=NOW + 641)
    assert seen.pending_at(NOW + 641) == work.pending_at(NOW + 641)
    assert not seen.expired_replies
    assert not seen.reply_finished("conv/task-2", "ping", now=NOW + 642).has_detached


def test_resolved_expired_timer_leaves_no_conflict_for_a_new_anonymous_timer() -> None:
    work = (
        Schedules()
        .tool_used(
            "old",
            "schedule",
            {"DurationSeconds": 5, "Prompt": "ping"},
            turn_id="a",
            monotonic_now=0,
        )
        .finish_turn("a", now=NOW, monotonic_now=0)
    )
    work, expired = work.expire_replies(NOW + 35)
    assert expired == 1
    work = work.reply_finished("conv/task-1", "ping", now=NOW + 40)
    assert not work.expired_replies
    work = work.tool_used(
        "new", "schedule", {"DurationSeconds": 600, "Prompt": "ping"}, turn_id="b", monotonic_now=45
    ).finish_turn("b", now=NOW + 45, monotonic_now=45)
    work = work.tool_returned("new", is_error=False, now=NOW + 645)
    assert work.reply_deadline(NOW + 646) == NOW + 675
    work = work.reply_finished("conv/task-2", "ping", now=NOW + 647)
    assert not work.has_detached and work.reply_deadline(NOW + 647) is None


def test_killed_detached_timer_without_a_callback_releases_keepalive_at_its_deadline() -> None:
    work = Schedules().tool_used(
        "timer", "schedule", {"DurationSeconds": 5, "Prompt": "ping"}, turn_id="a", monotonic_now=0
    )
    work = work.finish_turn("a", now=NOW, monotonic_now=0)
    work = work.tool_used(
        "kill", "manage_task", {"Action": "kill", "TaskId": "conv/task-1"}, turn_id="b"
    )
    work = work.tool_returned("kill", is_error=False, now=NOW + 1)
    assert work.reply_deadline(NOW + 5) == NOW + 35
    work, expired = work.expire_replies(NOW + 35)
    assert expired == 1
    assert not work.has_detached and not work.pending_at(NOW + 35)


def test_a_failed_or_other_tool_call_schedules_nothing() -> None:
    assert not _scheduled({"Prompt": "x"}, is_error=True).pending_at(NOW)
    other = Schedules().tool_used("t", "run_command", {"x": 1})
    assert other == Schedules()


def test_timer_duration_parsing_caps_bounds_and_rejects_non_finite_values() -> None:
    mono = 1000.0
    work = Schedules(max_timer_seconds=60.0)
    work = work.tool_used(
        "s1",
        "schedule",
        {"DurationSeconds": "1.5", "Prompt": "short"},
        turn_id="t1",
        monotonic_now=mono,
    )
    assert work.silence_floor_monotonic(("t1",)) == 1001.5

    capped = Schedules(max_timer_seconds=60.0).tool_used(
        "s2",
        "schedule",
        {"DurationSeconds": 999999, "Prompt": "huge"},
        turn_id="t1",
        monotonic_now=mono,
    )
    assert capped.silence_floor_monotonic(("t1",)) == 1060.0

    for bad in (-5, True, float("inf"), "abc"):
        invalid = Schedules().tool_used(
            "s-bad",
            "schedule",
            {"DurationSeconds": bad, "Prompt": "bad"},
            turn_id="t1",
            monotonic_now=mono,
        )
        assert invalid.silence_floor_monotonic(("t1",)) is None


def test_async_timer_survives_unconditional_activity_and_clears_on_manage_task_kill() -> None:
    mono = 500.0
    work = Schedules()
    work = work.tool_used(
        "s1",
        "schedule",
        {"DurationSeconds": 1800, "Prompt": "check metrics"},
        turn_id="t1",
        monotonic_now=mono,
    )
    work = work.tool_returned(
        "s1",
        is_error=False,
        now=NOW,
        content="Tool is running as a background task with task id: conv-1/task-384",
        monotonic_now=mono + 1.0,
    )
    assert work.silence_floor_monotonic(("t1",)) == mono + 1800.0
    steered = work.release_silence_floor("t1")
    assert steered.silence_floor_monotonic(("t1",)) is None
    work = work.on_assistant_text("t1", monotonic_now=mono + 10.0)
    work = work.on_input("t1", monotonic_now=mono + 60.0)
    work = work.on_assistant_text("t1", monotonic_now=mono + 65.0)
    assert work.silence_floor_monotonic(("t1",)) == mono + 1800.0

    work = work.tool_used(
        "k-other",
        "manage_task",
        {"Action": "kill", "TaskId": "conv-1/task-999"},
        turn_id="t1",
        monotonic_now=mono + 70.0,
    )
    work = work.tool_returned("k-other", is_error=False, now=NOW, monotonic_now=mono + 71.0)
    assert work.silence_floor_monotonic(("t1",)) == mono + 1800.0

    work = work.tool_used(
        "k-fail",
        "manage_task",
        {"Action": "kill", "TaskId": "conv-1/task-384"},
        turn_id="t1",
        monotonic_now=mono + 72.0,
    )
    work = work.tool_returned("k-fail", is_error=True, now=NOW, monotonic_now=mono + 73.0)
    assert work.silence_floor_monotonic(("t1",)) == mono + 1800.0

    work = work.tool_used(
        "k-ok",
        "manage_task",
        {"Action": "kill", "TaskId": "conv-1/task-384"},
        turn_id="t1",
        monotonic_now=mono + 74.0,
    )
    work = work.tool_returned("k-ok", is_error=False, now=NOW, monotonic_now=mono + 75.0)
    assert work.silence_floor_monotonic(("t1",)) is None


def test_conditional_timer_evicts_on_early_wakeup_and_floors_are_isolated_per_turn() -> None:
    mono = 100.0
    work = Schedules()
    work = work.tool_used(
        "s1",
        "schedule",
        {"DurationSeconds": 1800, "TimerCondition": "any", "Prompt": "wait"},
        turn_id="t1",
        monotonic_now=mono,
    )
    work = work.tool_returned(
        "s1",
        is_error=False,
        now=NOW,
        content="Tool is running as a background task with task id: conv-1/task-10",
        monotonic_now=mono + 1.0,
    )
    assert work.silence_floor_monotonic(("t1",)) == mono + 1800.0
    assert work.silence_floor_monotonic(("t1", "t2")) is None

    after_input = work.on_input("t1", monotonic_now=mono + 30.0)
    assert after_input.silence_floor_monotonic(("t1",)) is None

    after_tool = work.tool_used(
        "r1", "read_file", {"Path": "/x"}, turn_id="t1", monotonic_now=mono + 30.0
    )
    assert after_tool.silence_floor_monotonic(("t1",)) is None

    uncond = Schedules().tool_used(
        "u1",
        "schedule",
        {"DurationSeconds": 60, "Prompt": "tick"},
        turn_id="t1",
        monotonic_now=mono,
    )
    uncond = uncond.tool_returned(
        "u1", is_error=False, now=NOW, content="task id: conv-1/task-11", monotonic_now=mono + 1.0
    )
    assert uncond.silence_floor_monotonic(("t1",)) == mono + 60.0
    assert (
        uncond.on_assistant_text("t1", monotonic_now=mono + 65.0).silence_floor_monotonic(("t1",))
        is None
    )
    assert (
        uncond.finish_turn("t1", now=0, monotonic_now=mono).silence_floor_monotonic(("t1",)) is None
    )


def test_parent_schedule_tasks_filters_to_schedule_launch_rows() -> None:
    rows: list[dict[str, object]] = [
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [
                {
                    "name": "schedule",
                    "args": {"DurationSeconds": "10", "Prompt": '"ping-one"'},
                },
                {
                    "name": "run_command",
                    "args": {"CommandLine": "sleep 10"},
                },
            ],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": (
                "Created At: 2026-12-26T12:00:00+08:00\n"
                "Tool is running as a background task with task id: conv-1/task-2\n"
                "Task Description: Timer: 10s, Prompt: ping-one\n"
            ),
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": (
                "Created At: 2026-12-26T12:00:00+08:00\n"
                "Tool is running as a background task with task id: conv-1/task-3\n"
            ),
        },
    ]
    [(task_id, step_index, args, _)] = parent_schedule_tasks(rows)
    assert (task_id, step_index) == ("conv-1/task-2", 2)
    assert args == {"DurationSeconds": "10", "Prompt": '"ping-one"'}


def test_bind_task_id_supports_stringified_args_detach_and_kill() -> None:
    work = Schedules(reply_wait_seconds=30).tool_used(
        "call-1",
        "schedule",
        {"DurationSeconds": 10, "Prompt": "ping-one"},
        turn_id="turn-1",
        monotonic_now=100.0,
    )
    assert work.has_open_timer and work.has_unbound_timer
    args: dict[str, object] = {"DurationSeconds": "10", "Prompt": '"ping-one"'}
    work, matched = work.bind_task_id("conv-1/task-2", args)
    assert matched and not work.has_unbound_timer
    assert work.open_timer_tool_ids == frozenset({"call-1"})
    assert work.open_timer_task_ids == frozenset({"conv-1/task-2"})
    assert work.bind_task_id("conv-1/task-2", args) == (work, True)

    detached = work.finish_turn("turn-1", now=NOW, monotonic_now=100.0)
    [item] = detached.pending_at(NOW + 1)
    assert (item.kind, item.item_id) == (BackgroundKind.SCHEDULE, "conv-1/task-2")
    assert detached.reply_deadline(NOW + 1) is None

    # A tool_call_update(completed) with no rawOutput still transitions to reply wait.
    waiting = detached.tool_returned("call-1", is_error=False, now=NOW + 10, content="")
    assert waiting.reply_deadline(NOW + 10) == NOW + 40
    assert not waiting.reply_finished("conv-1/task-2", "ping-one", now=NOW + 13).has_detached

    # Kill removes the transcript-bound detached timer immediately and leaves trailing update a no-op.
    killed = detached.tool_used(
        "k1", "manage_task", {"Action": "kill", "TaskId": "conv-1/task-2"}, turn_id="turn-2"
    ).tool_returned("k1", is_error=False, now=NOW + 2, content="")
    assert not killed.has_detached
    assert killed.tool_returned("call-1", is_error=False, now=NOW + 2, content="") is killed
