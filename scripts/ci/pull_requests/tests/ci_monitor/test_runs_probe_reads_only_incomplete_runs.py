"""Ci monitor cases: runs probe reads only incomplete runs."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable

import pytest

from base.clock import Clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.system.hostport import Host
from meiva_meta_harness.host.net.tests.fake_url_opener import FakeUrlOpener
from meiva_meta_harness.host.system.tests.fake_commands import fake_host
from scripts.ci.pull_requests import commands as ci_utils
from scripts.ci.pull_requests import status
from scripts.ci.pull_requests.tests.test_ci_monitor import (
    APP_CHECK,
    TEST_CLOCK,
    CIStatus,
    GhFixture,
    core_rollup,
    status_check_rollup_entry,
)
from scripts.ci.pull_requests.tests.test_ci_monitor import gh as gh
from scripts.ci.pull_requests.tests.test_ci_monitor import no_sleep as no_sleep
from scripts.ci.pull_requests.tests.test_ci_monitor import poll as poll


def test_runs_probe_returns_none_on_bad_response() -> None:
    """A failed query is None (unanswerable), not [] (nothing scheduled) — the
    distinction is what keeps an unanswerable probe from reading as green."""
    response = subprocess.CompletedProcess([], 0, "not json", "boom")

    def answer(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return response

    host = fake_host(answer)
    assert status.runs_not_yet_reporting("abc123", None, host=host) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-08-24T22:36:05Z", 1787610965.0),
        ("bad", None),
    ],
)
def test_parse_ts(value: str | None, expected: float | None) -> None:
    assert status.parse_ts(value) == expected


@pytest.mark.parametrize(
    "verdict",
    [CIStatus.FAILED, CIStatus.NO_WORKFLOW_RUNS],
)
def test_wait_not_green_exits_one(
    no_sleep: Clock,
    poll: Callable[..., Host],
    capsys: pytest.CaptureFixture[str],
    verdict: CIStatus,
) -> None:
    host = poll(verdict)
    assert (
        ci_utils.main(
            ["1243", "--wait"],
            clock=no_sleep,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 1
    )
    assert "NOT green" in capsys.readouterr().err


def test_wait_pending_then_green(no_sleep: Clock, poll: Callable[..., Host]) -> None:
    host = poll(CIStatus.PENDING, CIStatus.PENDING, CIStatus.ALL_PASSED)
    assert (
        ci_utils.main(
            ["1243", "--wait"],
            clock=no_sleep,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 0
    )


def test_wait_no_checks_then_green(
    no_sleep: Clock, poll: Callable[..., Host], capsys: pytest.CaptureFixture[str]
) -> None:
    host = poll(CIStatus.NO_CHECKS, CIStatus.ALL_PASSED)
    assert (
        ci_utils.main(
            ["1243", "--wait"],
            clock=no_sleep,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 0
    )
    assert "no checks yet" in capsys.readouterr().err


def test_wait_transient_error_then_green(no_sleep: Clock, poll: Callable[..., Host]) -> None:
    # One gh/network hiccup must not kill the poll — only 3 consecutive do.
    host = poll(CIStatus.ERROR, CIStatus.PENDING, CIStatus.ALL_PASSED)
    assert (
        ci_utils.main(
            ["1243", "--wait"],
            clock=no_sleep,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 0
    )


def test_wait_three_consecutive_errors_exit_three(
    no_sleep: Clock, poll: Callable[..., Host], capsys: pytest.CaptureFixture[str]
) -> None:
    host = poll(CIStatus.ERROR)
    assert (
        ci_utils.main(
            ["1243", "--wait"],
            clock=no_sleep,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 3
    )
    assert "boom" in capsys.readouterr().err


def test_wait_timeout_while_pending_exits_one(
    no_sleep: Clock, poll: Callable[..., Host], capsys: pytest.CaptureFixture[str]
) -> None:
    # --timeout bounds the wait for run_background use (no watchdog there);
    # a still-pending PR at the deadline is a failed watch, not a silent hang.
    host = poll(CIStatus.PENDING)
    assert (
        ci_utils.main(
            ["1243", "--wait", "--timeout", "1"],
            clock=no_sleep,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 1
    )
    assert "timed out" in capsys.readouterr().err


def test_one_shot_behavior_unchanged(gh: GhFixture, capsys: pytest.CaptureFixture[str]) -> None:
    """Legacy contract: without --wait, a PENDING probe prints and exits 0 —
    a one-shot query, not a poller."""
    host = gh([APP_CHECK, status_check_rollup_entry("backend", "", status="IN_PROGRESS")])
    assert (
        ci_utils.main(
            ["1243"], host=host, clock=TEST_CLOCK, open_url=FakeUrlOpener(), workflows=True, env={}
        )
        == 0
    )
    out = capsys.readouterr()
    assert "pending" in out.out.lower()


@pytest.mark.parametrize(
    "verdict",
    [
        CIStatus.ALL_PASSED,
        CIStatus.FAILED,
    ],
)
def test_settled_verdicts_are_terminal(verdict: CIStatus) -> None:
    assert verdict.is_terminal


def test_pending_is_not_terminal() -> None:
    assert not CIStatus.PENDING.is_terminal


def test_json_probe_carries_terminal_flag(
    gh: GhFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """The --json one-shot output includes `terminal`, so a subprocess-based
    watcher can decide without re-deriving the verdict domain."""
    host = gh([APP_CHECK, status_check_rollup_entry("backend (pytest + pyright)", "SUCCESS")])
    assert (
        ci_utils.main(
            ["1243", "--json"],
            host=host,
            clock=TEST_CLOCK,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 0
    )
    payload = object_of(json.loads, capsys.readouterr().out)
    assert is_object_dict(payload)
    assert payload["verdict"] == "all_passed"
    assert payload["terminal"] is True
    assert "gate_checks" not in payload


def test_json_probe_reports_draft_and_core_skipped(
    gh: GhFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    host = gh(core_rollup("SKIPPED"), is_draft=True, main_completed=True)
    assert (
        ci_utils.main(
            ["1243", "--json"],
            host=host,
            clock=TEST_CLOCK,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 1
    )
    payload = object_of(json.loads, capsys.readouterr().out)
    assert is_object_dict(payload)
    assert payload["verdict"] == "not_ready"
    assert payload["terminal"] is True
    assert payload["is_draft"] is True
    assert payload["core_skipped"]
