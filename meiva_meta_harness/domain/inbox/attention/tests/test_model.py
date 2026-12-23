from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest

from meiva_meta_harness.domain.inbox.attention.model import (
    STALE_AFTER,
    FocusEvent,
    QuietHours,
    Segment,
    UserSend,
    count_switches,
    segments,
    summarize,
)

T0 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
NO_QUIET = QuietHours(0, 0, "UTC")
_A1, _A2, _A3 = (UUID(f"0190a000-0000-7000-8000-00000000000{n}") for n in (1, 2, 3))


def _at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def test_rows_become_spans_that_end_at_the_next_change() -> None:
    events = [
        FocusEvent(_at(0), "tab", _A1),
        FocusEvent(_at(2), "tab", _A2),
        FocusEvent(_at(3), "tab", None),
    ]
    assert segments(events, until=_at(60)) == [
        Segment("tab", _A1, _at(0), _at(2)),
        Segment("tab", _A2, _at(2), _at(3)),
    ]


def test_a_heartbeat_extends_the_span_and_a_silent_stream_ends_after_one_stale_interval() -> None:
    events = [FocusEvent(_at(0), "tab", _A1), FocusEvent(_at(5), "tab", _A1)]
    [span] = segments(events, until=_at(120))
    assert span.start == _at(0)
    assert span.end == _at(5) + STALE_AFTER


def test_a_stream_that_resumes_after_going_silent_starts_a_new_span() -> None:
    events = [FocusEvent(_at(0), "tab", _A1), FocusEvent(_at(30), "tab", _A1)]
    spans = segments(events, until=_at(31))
    assert [(s.start, s.end) for s in spans] == [
        (_at(0), _at(0) + STALE_AFTER),
        (_at(30), _at(31)),
    ]


def test_clients_are_separate_streams() -> None:
    events = [
        FocusEvent(_at(0), "desk", _A1),
        FocusEvent(_at(1), "pad", _A2),
        FocusEvent(_at(2), "desk", None),
    ]
    spans = segments(events, until=_at(3))
    assert {(s.client_id, s.agent_uuid) for s in spans} == {("desk", _A1), ("pad", _A2)}


def test_a_switch_is_a_move_to_another_agent_without_a_long_break() -> None:
    spans = [
        Segment("tab", _A1, _at(0), _at(1)),
        Segment("tab", _A2, _at(1), _at(2)),
        Segment("tab", _A2, _at(3), _at(4)),
        Segment("tab", _A3, _at(60), _at(61)),
        Segment("tab", _A1, _at(61), _at(62)),
    ]
    assert count_switches(spans, since=_at(0), until=_at(120)) == 2
    assert count_switches(spans, since=_at(30), until=_at(120)) == 1


def test_moving_between_tabs_on_different_agents_is_a_switch() -> None:
    spans = [
        Segment("desk", _A1, _at(0), _at(1)),
        Segment("other-tab", _A2, _at(1), _at(2)),
        Segment("desk", _A1, _at(2), _at(3)),
    ]
    assert count_switches(spans, since=_at(0), until=_at(10)) == 2


def test_summary_counts_glances_and_looks_without_a_message() -> None:
    spans = [
        Segment("tab", _A1, _at(0), _at(0.25)),
        Segment("tab", _A2, _at(0.25), _at(10)),
        Segment("tab", _A3, _at(10), _at(12)),
    ]
    sends = [UserSend(_at(5), _A2), UserSend(_at(11), _A2)]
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
    overlap = quiet.overlap(
        datetime(2026, 12, 4, 22, tzinfo=UTC), datetime(2026, 12, 5, 1, tzinfo=UTC)
    )
    assert overlap == timedelta(hours=2)
    assert (
        quiet.overlap(datetime(2026, 12, 5, 12, tzinfo=UTC), datetime(2026, 12, 5, 14, tzinfo=UTC))
        == timedelta()
    )


def test_quiet_hours_follow_the_cluster_timezone() -> None:
    quiet = QuietHours(0, 6, "Asia/Shanghai")
    assert quiet.overlap(
        datetime(2026, 12, 4, 17, 30, tzinfo=UTC), datetime(2026, 12, 4, 18, 30, tzinfo=UTC)
    ) == timedelta(hours=1)
    assert (
        quiet.overlap(datetime(2026, 12, 4, 2, tzinfo=UTC), datetime(2026, 12, 4, 3, tzinfo=UTC))
        == timedelta()
    )


def test_quiet_hours_accepts_tzinfo_objects() -> None:
    shanghai = timezone(timedelta(hours=8))
    quiet = QuietHours(0, 6, shanghai)
    assert quiet.overlap(
        datetime(2026, 12, 4, 17, 30, tzinfo=UTC), datetime(2026, 12, 4, 18, 30, tzinfo=UTC)
    ) == timedelta(hours=1)


def test_unset_zone_has_no_quiet_time() -> None:
    assert QuietHours(0, 6, None).overlap(T0, _at(600)) == timedelta()


def test_equal_hours_mean_no_quiet_hours() -> None:
    assert NO_QUIET.overlap(T0, _at(600)) == timedelta()


def test_invalid_quiet_hours_are_refused() -> None:
    with pytest.raises(ValueError, match=r"0\.\.23"):
        QuietHours(24, 6, "UTC")
