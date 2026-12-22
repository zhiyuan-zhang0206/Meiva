# meiva:note
# `meiva/sdk_surface/pure/plans/installation/lifecycle_plan.py` unit tests: the clock a load
# carries over from the installation it replaces, and the failure a rollback ends with. Asserted by
# value; the loads and the rollbacks themselves are covered by the install tests.

from __future__ import annotations

from dataclasses import replace

from base.clock.tests.fakes import system_clock
from meiva.sdk_surface.installation import Installation
from meiva.sdk_surface.pure.plans.installation.lifecycle_plan import carried_clock, rollback_outcome


def test_a_load_carries_over_the_clock_the_replaced_installation_held() -> None:
    clock = system_clock()
    assert carried_clock(replace(Installation.bare(), clock=clock), None) is clock


def test_the_clock_the_caller_names_wins_over_the_replaced_installation() -> None:
    old, clock = system_clock(), system_clock()
    assert carried_clock(replace(Installation.bare(), clock=old), clock) is clock


def test_a_first_load_keeps_the_clock_it_is_given() -> None:
    clock = system_clock()
    assert carried_clock(None, clock) is clock
    assert carried_clock(None, None) is None


def test_a_primary_failure_stays_primary_and_collects_the_cleanup_failures_as_notes() -> None:
    primary = KeyError("plugin declaration")
    outcome = rollback_outcome(primary, [ValueError("a"), OSError("b")])
    assert outcome is None
    assert primary.__notes__ == [
        "SDK rollback also failed: ValueError: a",
        "SDK rollback also failed: OSError: b",
    ]


def test_a_primary_failure_with_a_clean_rollback_carries_no_notes() -> None:
    primary = KeyError("plugin declaration")
    assert rollback_outcome(primary, []) is None
    assert not hasattr(primary, "__notes__")


def test_with_no_primary_the_first_cleanup_failure_is_raised_with_the_later_ones_as_notes() -> None:
    first, second, third = ValueError("a"), OSError("b"), RuntimeError("c")
    outcome = rollback_outcome(None, [first, second, third])
    assert outcome is first
    assert first.__notes__ == [
        "SDK rollback also failed: OSError: b",
        "SDK rollback also failed: RuntimeError: c",
    ]
    assert not hasattr(second, "__notes__")


def test_a_lone_cleanup_failure_is_raised_as_it_is() -> None:
    only = ValueError("a")
    assert rollback_outcome(None, [only]) is only
    assert not hasattr(only, "__notes__")


def test_a_clean_rollback_with_no_primary_is_success() -> None:
    assert rollback_outcome(None, []) is None
