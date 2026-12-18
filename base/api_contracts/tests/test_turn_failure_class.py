"""The failure class of a turn that did not complete, derived from the journal's stored facts."""

import pytest

from base.api_contracts.status import HostTurnFailureClass, turn_failure_class

_CASES = [
    # (status, reason, cause, cancel requested) -> class
    ("failed", "not_submitted", None, False, HostTurnFailureClass.NOT_SUBMITTED),
    ("failed", "not_submitted", "auth", False, HostTurnFailureClass.AUTH),
    ("failed", "not_submitted", "quota", False, HostTurnFailureClass.QUOTA),
    ("failed", "interrupted", "quota", False, HostTurnFailureClass.QUOTA),
    ("failed", "interrupted", "auth", True, HostTurnFailureClass.AUTH),
    ("failed", "interrupted", None, True, HostTurnFailureClass.INTERRUPTED),
    ("failed", "interrupted", "host_stop", True, HostTurnFailureClass.INTERRUPTED),
    ("failed", "interrupted", "host_stop", False, HostTurnFailureClass.HOST_STOP),
    ("failed", "interrupted", None, False, HostTurnFailureClass.UNATTRIBUTED),
    ("reconciliation_required", "execution_uncertain", None, False, HostTurnFailureClass.UNCERTAIN),
    ("reconciliation_required", "daemon_restart", None, False, HostTurnFailureClass.HOST_STOP),
    ("reconciliation_required", "execution_uncertain", "quota", False, HostTurnFailureClass.QUOTA),
]


@pytest.mark.parametrize(("status", "reason", "cause", "cancel", "expected"), _CASES)
def test_each_stored_combination_has_one_class(
    status: str, reason: str, cause: str | None, cancel: bool, expected: HostTurnFailureClass
) -> None:
    assert turn_failure_class(status, reason, cause, cancel_requested=cancel) is expected


@pytest.mark.parametrize(
    ("status", "reason", "cause"),
    [
        ("completed", None, None),
        ("running", None, None),
        ("failed", None, None),
        ("failed", "not_submitted", "host_stop"),
        ("reconciliation_required", "daemon_restart", "host_stop"),
        ("failed", "execution_uncertain", None),
        ("reconciliation_required", "interrupted", None),
    ],
)
def test_a_combination_the_journal_cannot_hold_raises(
    status: str, reason: str | None, cause: str | None
) -> None:
    with pytest.raises(ValueError, match=r"failure class|cannot fail"):
        _ = turn_failure_class(status, reason, cause, cancel_requested=False)


@pytest.mark.parametrize(
    ("status", "reason", "cause"),
    [
        ("stalled", "interrupted", None),
        ("failed", "timed_out", None),
        ("failed", "interrupted", "billing"),
    ],
)
def test_an_unknown_stored_value_fails_fast(status: str, reason: str, cause: str | None) -> None:
    with pytest.raises(ValueError, match="is not a valid"):
        _ = turn_failure_class(status, reason, cause, cancel_requested=False)
