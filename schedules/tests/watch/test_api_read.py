# meiva:note
# A 502 must not read as an answer. A transient failure followed by an answer returns the answer and
# records the wait; a read that never answers raises naming the endpoint and how many attempts it
# took; a dropped connection (`EOF`, `i/o timeout`, ...) is as transient as a 502; a permanent
# status, a bad `--jq` expression and a DNS failure are not retried, because the retry policy
# belongs to the transport and this pins that the watch inherits it rather than a "retry
# everything" of its own.
# meiva:link schedules/README.md

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from typing import Literal

import pytest

from base.clock.tests.manual_timers import ManualTimers
from schedules.jobs.watch.api_read import read_api, read_previous_failed_jobs

_PATH = "repos/o/r/actions/runs/42/jobs?per_page=100"


def _answer(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 1, "", f"gh: {code}")


def _ok(body: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, body, "")


class _Gh:
    def __init__(self, *answers: subprocess.CompletedProcess[str]) -> None:
        self._answers = list(answers)
        self.argv: list[list[str]] = []

    def __call__(
        self,
        argv: Sequence[str],
        /,
        *,
        timeout: float,
        capture_output: Literal[True],
        text: Literal[True],
    ) -> subprocess.CompletedProcess[str]:
        self.argv.append(list(argv))
        return self._answers[min(len(self.argv), len(self._answers)) - 1]


def test_a_transient_answer_is_retried_and_the_read_answers() -> None:
    gh = _Gh(_answer("502 Bad Gateway"), _ok("{}"))
    timers = ManualTimers()

    assert read_api(_PATH, run_process=gh, timers=timers) == "{}"
    assert len(gh.argv) == 2
    assert timers.sleeps == [2]


def test_a_read_that_never_answers_names_the_endpoint_and_the_attempts() -> None:
    gh = _Gh(_answer("502 Bad Gateway"))
    timers = ManualTimers()

    with pytest.raises(RuntimeError) as caught:
        read_api(_PATH, run_process=gh, timers=timers)

    assert _PATH in str(caught.value)
    assert "after 4 attempt(s)" in str(caught.value)
    assert len(gh.argv) == 4
    assert timers.sleeps == [2, 4, 6]


def test_a_permanent_answer_is_not_retried() -> None:
    gh = _Gh(_answer("404 Not Found"))
    timers = ManualTimers()

    with pytest.raises(RuntimeError) as caught:
        read_api(_PATH, run_process=gh, timers=timers)

    assert "after 1 attempt(s)" in str(caught.value)
    assert timers.sleeps == []


@pytest.mark.parametrize(
    "stderr",
    [
        'Get "https://api.github.com/repos/o/r/actions/runs/42/jobs": EOF',
        'Get "https://api.github.com/repos/o/r": dial tcp 140.82.112.5:443: i/o timeout',
        'Get "https://api.github.com/repos/o/r": read tcp 10.0.0.2:5555->140.82.112.5:443: '
        "read: connection reset by peer",
        'Get "https://api.github.com/repos/o/r": net/http: TLS handshake timeout',
        'Get "https://api.github.com/repos/o/r": context deadline exceeded '
        "(Client.Timeout exceeded while awaiting headers)",
    ],
)
def test_a_dropped_connection_is_retried_and_the_read_answers(stderr: str) -> None:
    gh = _Gh(_answer(stderr), _answer(stderr), _ok("{}"))
    timers = ManualTimers()

    assert read_api(_PATH, run_process=gh, timers=timers) == "{}"
    assert len(gh.argv) == 3
    assert timers.sleeps == [2, 4]


def test_a_connection_that_stays_down_fails_after_the_bounded_attempts() -> None:
    gh = _Gh(_answer('Get "https://api.github.com/x": EOF'))
    timers = ManualTimers()

    with pytest.raises(RuntimeError) as caught:
        read_api(_PATH, run_process=gh, timers=timers)

    assert "after 4 attempt(s)" in str(caught.value)
    assert timers.sleeps == [2, 4, 6]


@pytest.mark.parametrize(
    "stderr",
    [
        "gh: invalid jq expression: unexpected EOF",
        'Get "https://nonexistent.invalid/": dial tcp: lookup nonexistent.invalid: no such host',
        "gh: HTTP 403: Resource not accessible by integration",
    ],
)
def test_an_error_that_a_retry_cannot_cure_is_not_retried(stderr: str) -> None:
    gh = _Gh(_answer(stderr))
    timers = ManualTimers()

    with pytest.raises(RuntimeError) as caught:
        read_api(_PATH, run_process=gh, timers=timers)

    assert "after 1 attempt(s)" in str(caught.value)
    assert timers.sleeps == []


def test_a_status_digit_run_inside_an_id_is_not_a_status() -> None:
    gh = _Gh(_answer("gh: Not Found (HTTP 404) for runs/47295021502/jobs"))
    timers = ManualTimers()

    with pytest.raises(RuntimeError) as caught:
        read_api(_PATH, run_process=gh, timers=timers)

    assert "after 1 attempt(s)" in str(caught.value)


def test_previous_failed_jobs_lists_the_exact_attempt_and_ignores_green_jobs() -> None:
    calls: list[str] = []

    def read(path: str) -> str:
        calls.append(path)
        return '{"jobs":[{"name":"backend","conclusion":"success"},{"name":"e2e","conclusion":"failure"}]}'

    assert read_previous_failed_jobs("o/r", 42, 2, read) == ("e2e",)
    assert calls == ["repos/o/r/actions/runs/42/attempts/1/jobs?per_page=100"]


def test_unreadable_previous_jobs_are_unknown() -> None:
    gh = _Gh(_answer("404 Not Found"))

    def read(path: str) -> str:
        return read_api(path, run_process=gh, timers=ManualTimers())

    assert read_previous_failed_jobs("o/r", 42, 2, read) is None
