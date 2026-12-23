from __future__ import annotations

import pytest

from meiva_meta_harness.host.net.tests.fake_url_opener import FakeUrlOpener
from scripts.ci.pull_requests import commands as ci_utils
from scripts.ci.pull_requests.tests.ci_evidence import rerun_host
from scripts.ci.pull_requests.tests.test_ci_monitor import (
    TEST_CLOCK,
)


def test_rerun_failed_jobs_forwards_and_reports_errors(capsys: pytest.CaptureFixture[str]) -> None:
    host = rerun_host(
        [{"name": "lint", "job_id": 104, "run_id": 11, "conclusion": "failure"}],
        post_error="gh: rate limited",
        query_error=False,
    )
    assert (
        ci_utils.main(
            ["42", "--rerun-failed-jobs"],
            clock=TEST_CLOCK,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 3
    )
    assert "Re-run failed: lint: gh: rate limited" in capsys.readouterr().out


def test_rerun_failed_jobs_success_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    host = rerun_host(
        [{"name": "lint", "job_id": 104, "run_id": 11, "conclusion": "FAILURE"}],
        post_error="",
        query_error=False,
    )
    assert (
        ci_utils.main(
            ["42", "--rerun-failed-jobs"],
            clock=TEST_CLOCK,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 0
    )
    assert "Re-ran lint" in capsys.readouterr().out


def test_rerun_failed_jobs_reports_mixed_outcomes(capsys: pytest.CaptureFixture[str]) -> None:
    # meiva:note
    # A rerun that partly lands and partly waits prints both lines and exits
    # 5: the waiting remainder governs the exit.
    host = rerun_host(
        [
            {"name": "lint", "job_id": 104, "run_id": 11, "conclusion": "FAILURE"},
            {
                "name": "backend shard (8/16)",
                "job_id": 1002,
                "run_id": 12,
                "conclusion": "failure",
                "run_status": "in_progress",
            },
        ],
        post_error="",
        query_error=False,
    )
    assert (
        ci_utils.main(
            ["42", "--rerun-failed-jobs"],
            clock=TEST_CLOCK,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 5
    )
    out = capsys.readouterr().out
    assert "Re-ran lint" in out
    assert "Waiting: backend shard (8/16)" in out


def test_rerun_failed_jobs_query_failure_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    # meiva:note
    # A failed GitHub query must not read as "no failed jobs":
    # the error is reported on stderr and the exit code flips to 1.
    host = rerun_host([], post_error="", query_error=True)

    assert (
        ci_utils.main(
            ["42", "--rerun-failed-jobs", "--dry-run"],
            clock=TEST_CLOCK,
            host=host,
            open_url=FakeUrlOpener(),
            workflows=True,
            env={},
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "Failed to list failed jobs" in captured.err
    assert "No failed jobs" not in captured.out
