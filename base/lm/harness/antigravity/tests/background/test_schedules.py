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


def test_register_detached_schedule_tracks_timer_cron_and_deduplicates() -> None:
    work = Schedules(reply_wait_seconds=30.0)
    work, matched = work.register_detached_schedule(
        "conv-1/task-10",
        {"DurationSeconds": "1500", "Prompt": '"check job"'},
        now=NOW,
    )
    assert matched
    [timer] = work.pending_at(NOW)
    assert (timer.kind, timer.item_id) == (BackgroundKind.SCHEDULE, "conv-1/task-10")
    assert (timer.scheduled_at, timer.until) == (NOW + 1500.0, NOW + 1530.0)
    assert work.reply_deadline(NOW + 1499.0) is None
    assert work.reply_deadline(NOW + 1500.0) == NOW + 1530.0

    again, dup_matched = work.register_detached_schedule(
        "conv-1/task-10", {"DurationSeconds": "1500", "Prompt": '"check job"'}, now=NOW + 5.0
    )
    assert dup_matched and again is work

    work, cron_matched = work.register_detached_schedule(
        "conv-1/task-11", {"CronExpression": '"*/5 * * * *"', "Prompt": '"tick"'}, now=NOW
    )
    assert cron_matched
    assert {item.item_id for item in work.pending_at(NOW)} == {"conv-1/task-10", "conv-1/task-11"}

    unchanged, empty_matched = work.register_detached_schedule("", {"DurationSeconds": 10}, now=NOW)
    assert not empty_matched and unchanged is work


def test_detached_schedule_closed_guard_prevents_resurrection_after_fire_or_kill() -> None:
    work = Schedules(reply_wait_seconds=30.0)
    work, _ = work.register_detached_schedule(
        "conv-1/task-10", {"DurationSeconds": "1500", "Prompt": '"check job"'}, now=NOW
    )
    work, _ = work.register_detached_schedule(
        "conv-1/task-11", {"CronExpression": '"*/5 * * * *"', "Prompt": '"tick"'}, now=NOW
    )

    fired = work.reply_finished("conv-1/task-10", "check job", now=NOW + 1501.0)
    assert [item.item_id for item in fired.pending_at(NOW + 1501.0)] == ["conv-1/task-11"]
    resurrected, guarded = fired.register_detached_schedule(
        "conv-1/task-10", {"DurationSeconds": 1500, "Prompt": "check job"}, now=NOW + 1502.0
    )
    assert guarded and resurrected is fired

    killed = fired.tool_used(
        "k1",
        "manage_task",
        {"Action": '"kill"', "TaskId": '"conv-1/task-11"'},
        turn_id="idle:20",
    ).tool_returned("k1", is_error=False, now=NOW + 1503.0, content="")
    assert killed.pending_at(NOW + 1503.0) == ()
    resurrected_cron, cron_guarded = killed.register_detached_schedule(
        "conv-1/task-11", {"CronExpression": "*/5 * * * *", "Prompt": "tick"}, now=NOW + 1504.0
    )
    assert cron_guarded and resurrected_cron is killed


def test_manage_task_kill_content_fallback_and_empty_turn_guard() -> None:
    work = Schedules().tool_used(
        "fg", "schedule", {"DurationSeconds": 600, "Prompt": "fg"}, turn_id="t1", monotonic_now=0.0
    )
    work, _ = work.register_detached_schedule(
        "conv-1/task-20", {"DurationSeconds": 1500, "Prompt": "bg"}, now=NOW
    )
    # Kill without TaskId in args extracts the cancelled task from content and never wildcard-kills fg.
    killed = work.tool_used("k-bg", "manage_task", {"Action": '"kill"'}, turn_id="").tool_returned(
        "k-bg", is_error=False, now=NOW + 1.0, content='Task "conv-1/task-20" cancelled.'
    )
    assert killed.pending_at(NOW + 1.0) == ()
    assert killed.timer_ids == frozenset({"fg"})


def test_reply_finished_records_closed_task_ids_for_expired_and_anonymous_timers() -> None:
    work = Schedules().tool_used(
        "old", "schedule", {"DurationSeconds": 5, "Prompt": "ping"}, turn_id="a", monotonic_now=0
    )
    work, _ = work.bind_task_id("conv-1/task-5", {"DurationSeconds": 5, "Prompt": "ping"})
    work = work.finish_turn("a", now=NOW, monotonic_now=0)
    expired, count = work.expire_replies(NOW + 35)
    assert count == 1
    consumed = expired.reply_finished("conv-1/task-5", "ping", now=NOW + 40)
    assert "conv-1/task-5" in consumed.closed_task_ids
    same, guarded = consumed.register_detached_schedule(
        "conv-1/task-5", {"DurationSeconds": 5, "Prompt": "ping"}, now=NOW + 41
    )
    assert guarded and same is consumed

    # Unbound anonymous expired timer also closes the resolved sender.
    anon = Schedules().tool_used(
        "old2", "schedule", {"DurationSeconds": 5, "Prompt": "pong"}, turn_id="b", monotonic_now=0
    )
    anon = anon.finish_turn("b", now=NOW, monotonic_now=0)
    anon_exp, _ = anon.expire_replies(NOW + 35)
    anon_done = anon_exp.reply_finished("conv-1/task-6", "pong", now=NOW + 40)
    assert "conv-1/task-6" in anon_done.closed_task_ids

    # Live anonymous candidate also closes sender when resolved by unique prompt match.
    live = Schedules().tool_used(
        "live", "schedule", {"DurationSeconds": 5, "Prompt": "solo"}, turn_id="c", monotonic_now=0
    )
    live = live.finish_turn("c", now=NOW, monotonic_now=0)
    live_done = live.reply_finished("conv-1/task-7", "solo", now=NOW + 6)
    assert "conv-1/task-7" in live_done.closed_task_ids


def _pending_until(work: Schedules, now: float) -> dict[str, float | None]:
    return {item.description: item.until for item in work.pending_at(now)}


def test_note_reply_progress_extends_only_due_and_returned_timers_without_shrinking() -> None:
    work = Schedules(reply_wait_seconds=30)
    for tool_id, duration in (("due", 5), ("future", 60), ("returned", 120)):
        work = work.tool_used(
            tool_id,
            "schedule",
            {"DurationSeconds": duration, "Prompt": tool_id},
            turn_id="t1",
            monotonic_now=0,
        )
    work = work.finish_turn("t1", now=NOW, monotonic_now=0)

    # Nothing is due at NOW + 4, so progress leaves all deadlines untouched.
    assert work.note_reply_progress(NOW + 4) is work
    assert work.reply_deadline(NOW + 5) == NOW + 35

    # Only the due timer extends at NOW + 15; the future timer stays at NOW + 90.
    extended = work.note_reply_progress(NOW + 15)
    assert extended.reply_deadline(NOW + 15) == NOW + 45
    assert _pending_until(extended, NOW + 15) == {
        'schedule {"DurationSeconds": 5, "Prompt": "due"}': NOW + 45,
        'schedule {"DurationSeconds": 60, "Prompt": "future"}': NOW + 90,
        'schedule {"DurationSeconds": 120, "Prompt": "returned"}': NOW + 150,
    }

    # Calling with an earlier timestamp never shrinks an already-extended deadline.
    assert extended.note_reply_progress(NOW + 10) is extended

    # A returned timer in `replies` also extends on progress.
    returned = extended.tool_returned("returned", is_error=False, now=NOW + 16)
    assert returned.reply_deadline(NOW + 16) == NOW + 45
    returned = returned.note_reply_progress(NOW + 20)
    assert returned.reply_deadline(NOW + 20) == NOW + 50
    assert _pending_until(returned, NOW + 20) == {
        'schedule {"DurationSeconds": 5, "Prompt": "due"}': NOW + 50,
        'schedule {"DurationSeconds": 60, "Prompt": "future"}': NOW + 90,
        'schedule {"DurationSeconds": 120, "Prompt": "returned"}': NOW + 50,
    }

    # Progress after expiry never resurrects removed timers.
    expired, count = returned.expire_replies(NOW + 50)
    assert count == 2
    assert expired.note_reply_progress(NOW + 51) is expired
    assert expired.reply_deadline(NOW + 51) is None
