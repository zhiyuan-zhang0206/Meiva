import asyncio

import pytest

from meiva_harness.agent.runtime.control import (
    ExitVerdict,
    FailureAction,
    exit_verdict,
    failure_action,
)


@pytest.mark.parametrize(
    ("late", "stopped", "action"),
    [
        (False, False, FailureAction.WARN_AND_INTERRUPT),
        (True, False, FailureAction.REPORT_TO_SERVICE),
    ],
)
def test_a_failed_watcher_aborts_its_node_unless_it_was_already_handed_to_the_service(
    late: bool, stopped: bool, action: FailureAction
) -> None:
    assert failure_action(late=late, stopped=stopped) is action


_WATCHER = ValueError("watcher cleanup failed")
_PRIMARY = RuntimeError("body failed")
_CALLER_CANCEL = asyncio.CancelledError()


def test_a_clean_unwind_raises_nothing_unless_the_caller_was_cancelled_with_no_primary_failure() -> (
    None
):
    quiet = ExitVerdict(retain=False, raised=None, cause=None, note=None)
    assert exit_verdict(unwound=True, error=None, primary=None, cancellation=None) == quiet
    assert exit_verdict(unwound=True, error=None, primary=_PRIMARY, cancellation=None) == quiet
    assert (
        exit_verdict(unwound=True, error=None, primary=_PRIMARY, cancellation=_CALLER_CANCEL)
        == quiet
    )
    cancelled = exit_verdict(unwound=True, error=None, primary=None, cancellation=_CALLER_CANCEL)
    assert cancelled == ExitVerdict(retain=False, raised=_CALLER_CANCEL, cause=None, note=None)


def test_a_watcher_still_running_at_the_deadline_is_retained_and_still_honours_the_cancel() -> None:
    retained = exit_verdict(unwound=False, error=None, primary=None, cancellation=None)
    assert retained == ExitVerdict(retain=True, raised=None, cause=None, note=None)
    with_cancel = exit_verdict(unwound=False, error=None, primary=None, cancellation=_CALLER_CANCEL)
    assert with_cancel.retain
    assert with_cancel.raised is _CALLER_CANCEL
    with_primary = exit_verdict(
        unwound=False, error=None, primary=_PRIMARY, cancellation=_CALLER_CANCEL
    )
    assert with_primary == ExitVerdict(retain=True, raised=None, cause=None, note=None)


def test_a_watcher_error_beside_a_primary_failure_keeps_the_primary_and_groups_the_secondary() -> (
    None
):
    verdict = exit_verdict(unwound=True, error=_WATCHER, primary=_PRIMARY, cancellation=None)
    assert verdict.raised is _PRIMARY
    assert verdict.cause is not None
    assert verdict.cause.exceptions == (_WATCHER,)
    assert verdict.note == f"interrupt watcher cleanup also failed: {_WATCHER!r}"


def test_a_caller_cancellation_stands_in_for_the_primary_failure_when_there_is_none() -> None:
    verdict = exit_verdict(unwound=True, error=_WATCHER, primary=None, cancellation=_CALLER_CANCEL)
    assert verdict.raised is _CALLER_CANCEL
    assert verdict.cause is not None
    assert verdict.cause.exceptions == (_WATCHER,)
    both = exit_verdict(unwound=True, error=_WATCHER, primary=_PRIMARY, cancellation=_CALLER_CANCEL)
    assert both.raised is _PRIMARY
