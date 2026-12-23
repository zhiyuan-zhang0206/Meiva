"""The reason a Host gives for ending."""

from __future__ import annotations

import errno

import pytest

from meiva_meta_harness.agent_host.lifecycle.fatal import fatal_reason


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ValueError("host.json has\n  no node"), "host.json has no node"),
        (
            FileNotFoundError(errno.ENOENT, "No such file", "/h/token"),
            "[Errno 2] No such file: '/h/token'",
        ),
        (KeyError("node"), "KeyError: 'node'"),
        (RuntimeError(), "RuntimeError"),
        (
            ExceptionGroup("g", [OSError("address in use"), ValueError("b")]),
            "address in use; b",
        ),
    ],
)
def test_the_reason_is_one_line(error: Exception, reason: str) -> None:
    assert fatal_reason(error) == reason


def test_a_long_reason_is_cut() -> None:
    assert len(fatal_reason(ValueError("x" * 5000))) < 700
