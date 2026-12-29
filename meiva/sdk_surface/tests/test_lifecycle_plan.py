# meiva:note
# `meiva/sdk_surface/context/installation/plans/lifecycle_plan.py` unit tests: the clock a load
# carries over from the installation it replaces, and the failure a rollback ends with. Asserted by
# value; the loads and the rollbacks themselves are covered by the install tests.

from __future__ import annotations

from meiva.sdk_surface.context.installation.plans.lifecycle_plan import rollback_outcome


def test_a_primary_failure_stays_primary_and_collects_the_cleanup_failures_as_notes() -> None:
    primary = KeyError("plugin declaration")
    outcome = rollback_outcome(primary, [ValueError("a"), OSError("b")])
    assert outcome is None
    assert primary.__notes__ == [
        "SDK rollback also failed: ValueError: a",
        "SDK rollback also failed: OSError: b",
    ]


def test_with_no_primary_the_first_cleanup_failure_is_raised_with_the_later_ones_as_notes() -> None:
    first, second, third = ValueError("a"), OSError("b"), RuntimeError("c")
    outcome = rollback_outcome(None, [first, second, third])
    assert outcome is first
    assert first.__notes__ == [
        "SDK rollback also failed: OSError: b",
        "SDK rollback also failed: RuntimeError: c",
    ]
    assert not hasattr(second, "__notes__")
