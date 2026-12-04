from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from base.agents.inbox.attention.model import (
    STALE_AFTER,
    AttentionPolicy,
    AttentionReason,
    FocusEvent,
    PriorReminder,
    QuietHours,
    Segment,
    UserSend,
    count_switches,
    quota_state,
    reasons_to_remind,
    segments,
    summarize,
)
from base.agents.inbox.attention.texts import reminder_note, report_text

T0 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
NO_QUIET = QuietHours(0, 0, "UTC")


def _at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def _policy(
    *, quiet: QuietHours = NO_QUIET, max_5h: int = 3, max_week: int = 100
) -> AttentionPolicy:
    return AttentionPolicy(
        reminders_enabled=True,
        quiet=quiet,
        max_switches_5h=max_5h,
        max_switches_week=max_week,
    )


def test_rows_become_spans_that_end_at_the_next_change() -> None:
    events = [
        FocusEvent(_at(0), "tab", 1),
        FocusEvent(_at(2), "tab", 2),
        FocusEvent(_at(3), "tab", None),
    ]
    assert segments(events, until=_at(60)) == [
        Segment("tab", 1, _at(0), _at(2)),
        Segment("tab", 2, _at(2), _at(3)),
    ]


def test_a_heartbeat_extends_the_span_and_a_silent_stream_ends_after_one_stale_interval() -> None:
    events = [FocusEvent(_at(0), "tab", 1), FocusEvent(_at(5), "tab", 1)]
    [span] = segments(events, until=_at(120))
    assert span.start == _at(0)
    assert span.end == _at(5) + STALE_AFTER


def test_a_stream_that_resumes_after_going_silent_starts_a_new_span() -> None:
    events = [FocusEvent(_at(0), "tab", 1), FocusEvent(_at(30), "tab", 1)]
    spans = segments(events, until=_at(31))
    assert [(s.start, s.end) for s in spans] == [
        (_at(0), _at(0) + STALE_AFTER),
        (_at(30), _at(31)),
    ]


def test_clients_are_separate_streams() -> None:
    events = [
        FocusEvent(_at(0), "desk", 1),
        FocusEvent(_at(1), "pad", 2),
        FocusEvent(_at(2), "desk", None),
    ]
    spans = segments(events, until=_at(3))
    assert {(s.client_id, s.agent_id) for s in spans} == {("desk", 1), ("pad", 2)}


def test_a_switch_is_a_move_to_another_agent_without_a_long_break() -> None:
    spans = [
        Segment("tab", 1, _at(0), _at(1)),
        Segment("tab", 2, _at(1), _at(2)),
        Segment("tab", 2, _at(3), _at(4)),
        Segment("tab", 3, _at(60), _at(61)),
        Segment("tab", 1, _at(61), _at(62)),
    ]
    assert count_switches(spans, since=_at(0), until=_at(120)) == 2
    assert count_switches(spans, since=_at(30), until=_at(120)) == 1


def test_moving_between_tabs_on_different_agents_is_a_switch() -> None:
    spans = [
        Segment("desk", 1, _at(0), _at(1)),
        Segment("other-tab", 2, _at(1), _at(2)),
        Segment("desk", 1, _at(2), _at(3)),
    ]
    assert count_switches(spans, since=_at(0), until=_at(10)) == 2


def test_summary_counts_glances_and_looks_without_a_message() -> None:
    spans = [
        Segment("tab", 1, _at(0), _at(0.25)),
        Segment("tab", 2, _at(0.25), _at(10)),
        Segment("tab", 3, _at(10), _at(12)),
    ]
    sends = [UserSend(_at(5), 2), UserSend(_at(11), 2)]
    summary = summarize(spans, sends, since=_at(0), until=_at(60), quiet=NO_QUIET)
    assert summary.segments == 3
    assert summary.glances == 1
    assert summary.view_only_segments == 2
    assert summary.switches == 2
    assert summary.sends == 2
    assert summary.focused_seconds == pytest.approx(12 * 60)
    assert summary.quiet_seconds == 0


def test_quiet_hours_can_cross_midnight() -> None:
    quiet = QuietHours(23, 6, "UTC")
    assert quiet.window_containing(datetime(2026, 12, 4, 23, 30, tzinfo=UTC)) == (
        datetime(2026, 12, 4, 23, tzinfo=UTC),
        datetime(2026, 12, 5, 6, tzinfo=UTC),
    )
    assert quiet.window_containing(datetime(2026, 12, 5, 2, 0, tzinfo=UTC)) is not None
    assert quiet.window_containing(datetime(2026, 12, 5, 12, 0, tzinfo=UTC)) is None
    overlap = quiet.overlap(
        datetime(2026, 12, 4, 22, tzinfo=UTC), datetime(2026, 12, 5, 1, tzinfo=UTC)
    )
    assert overlap == timedelta(hours=2)


def test_quiet_hours_follow_the_cluster_timezone() -> None:
    quiet = QuietHours(0, 6, "Asia/Shanghai")
    assert quiet.window_containing(datetime(2026, 12, 4, 17, 30, tzinfo=UTC)) is not None
    assert quiet.window_containing(datetime(2026, 12, 4, 2, 0, tzinfo=UTC)) is None


def test_unset_zone_skips_quiet_hours_but_preserves_rolling_limits() -> None:
    policy = _policy(quiet=QuietHours(0, 6, None), max_5h=3)
    state = quota_state(_hopping(4), now=_at(10), policy=policy)
    assert state.reasons == (AttentionReason.SWITCHES_5H,)
    assert "4 times in the last 5 hours" in reminder_note(state, policy)


def test_equal_hours_mean_no_quiet_hours() -> None:
    assert NO_QUIET.window_containing(T0) is None
    assert NO_QUIET.overlap(T0, _at(600)) == timedelta()


def test_invalid_quiet_hours_are_refused() -> None:
    with pytest.raises(ValueError, match=r"0\.\.23"):
        QuietHours(24, 6, "UTC")


def _hopping(count: int, *, start: float = 0) -> list[FocusEvent]:
    return [FocusEvent(_at(start + i), "tab", 1 + i % 2) for i in range(count + 1)]


def test_quota_state_names_every_crossed_quota() -> None:
    now = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
    events = [
        FocusEvent(now - timedelta(minutes=30) + timedelta(minutes=i), "tab", 1 + i % 2)
        for i in range(6)
    ]
    state = quota_state(events, now=now, policy=_policy(quiet=QuietHours(0, 6, "UTC"), max_5h=3))
    assert state.switches_5h == 5
    assert state.reasons == (AttentionReason.QUIET_HOURS, AttentionReason.SWITCHES_5H)


def test_within_quota_has_no_reasons() -> None:
    state = quota_state(_hopping(2), now=_at(10), policy=_policy(max_5h=3))
    assert state.reasons == ()


def test_an_agent_hears_about_each_crossing_once_within_its_span() -> None:
    policy = _policy(quiet=QuietHours(0, 6, "UTC"), max_5h=3)
    now = datetime(2026, 12, 5, 2, 0, tzinfo=UTC)
    state = quota_state(
        [FocusEvent(now - timedelta(minutes=10 - i), "tab", 1 + i % 2) for i in range(6)],
        now=now,
        policy=policy,
    )
    assert reasons_to_remind(state, [], policy=policy) == state.reasons
    tonight = PriorReminder(now - timedelta(hours=1), frozenset(state.reasons))
    assert reasons_to_remind(state, [tonight], policy=policy) == ()
    last_night = PriorReminder(now - timedelta(hours=23), frozenset({AttentionReason.QUIET_HOURS}))
    assert reasons_to_remind(state, [last_night], policy=policy) == state.reasons
    long_ago = PriorReminder(now - timedelta(hours=6), frozenset({AttentionReason.SWITCHES_5H}))
    assert AttentionReason.SWITCHES_5H in reasons_to_remind(state, [long_ago], policy=policy)


def test_reminder_note_states_the_facts_and_asks_for_one_brief_suggestion() -> None:
    policy = _policy(quiet=QuietHours(0, 6, "UTC"), max_5h=3)
    now = datetime(2026, 12, 5, 1, 40, tzinfo=UTC)
    events = [FocusEvent(now - timedelta(minutes=10 - i), "tab", 1 + i % 2) for i in range(6)]
    note = reminder_note(quota_state(events, now=now, policy=policy), policy)
    assert "01:40" in note
    assert "00:00-06:00" in note
    assert "5 times in the last 5 hours (their limit is 3)" in note
    assert "not a message from the user" in note
    assert "Do not repeat" in note


def test_report_text_sets_facts_against_limits_and_recent_days() -> None:
    policy = _policy(max_5h=60, max_week=600)
    spans = segments(_hopping(4), until=_at(10))
    summary = summarize(spans, [], since=_at(0), until=_at(60), quiet=policy.quiet)
    state = quota_state(_hopping(4), now=_at(60), policy=policy)
    text = report_text(
        local=_at(60),
        policy=policy,
        last_hour=summary,
        today=summary,
        state=state,
        previous_days_switches=[10, 30, 20],
    )
    assert "Last hour: 4 switches" in text
    assert "limit 60" in text
    assert "median 20 switches a day" in text
    assert "Past quota now: none." in text
