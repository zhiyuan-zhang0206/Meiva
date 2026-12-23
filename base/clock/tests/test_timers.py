"""`Deadline`: what is left of a span measured on the clock it carries."""

from __future__ import annotations

from base.clock import Deadline
from base.clock.tests.manual_timers import ManualTimers


def test_a_spent_deadline_reports_no_time_left_rather_than_a_negative_span() -> None:
    manual = ManualTimers()
    deadline = Deadline(at=10.0, timers=manual)
    assert deadline.left() == 10.0
    manual.advance(11.0)
    assert deadline.left() is None
