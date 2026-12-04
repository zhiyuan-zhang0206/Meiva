from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests.fixtures.clock_shift import resolve_clock_at

_PLUGIN = ("-p", "tests.fixtures.clock_shift", "-p", "no:cacheprovider")
_CLOCK_READING_TEST = """
from datetime import UTC, datetime

def test_the_year_is_2031():
    assert datetime.now(UTC).year == 2031
"""
_TWO_FAILURES = """
def test_a(): assert False
def test_b(): assert False
def test_c(): pass
"""


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2026-12-04T10:00:00+00:00", "2026-12-05T08:30:00+00:00"),
        ("2026-12-04T07:00:00+00:00", "2026-12-04T08:30:00+00:00"),
        ("2026-12-04T08:30:00+00:00", "2026-12-05T08:30:00+00:00"),
        ("2026-07-01T00:00:00+00:00", "2026-07-01T07:30:00+00:00"),
    ],
)
def test_the_next_los_angeles_half_past_midnight(now: str, expected: str) -> None:
    resolved = resolve_clock_at("next:America/Los_Angeles@00:30", lambda: _utc(now))

    assert resolved == _utc(expected)


def test_the_next_local_time_follows_the_zone_it_names() -> None:
    now = _utc("2026-12-04T10:00:00+00:00")

    assert resolve_clock_at("next:Asia/Shanghai@00:30", lambda: now) == _utc(
        "2026-12-04T16:30:00+00:00"
    )
    assert resolve_clock_at("next:UTC@00:30", lambda: now) == _utc("2026-12-05T00:30:00+00:00")


def test_a_clock_a_fixed_number_of_hours_ahead() -> None:
    now = _utc("2026-12-04T10:00:00+00:00")

    assert resolve_clock_at("in:24h", lambda: now) == _utc("2026-12-05T10:00:00+00:00")
    assert resolve_clock_at("in:0.5h", lambda: now) == _utc("2026-12-04T10:30:00+00:00")


def test_an_instant_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="names no zone"):
        resolve_clock_at("2026-12-05T00:30:00", lambda: _utc("2026-12-04T10:00:00+00:00"))


def test_the_shifted_clock_is_what_the_code_under_test_reads(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=_CLOCK_READING_TEST)

    plain = pytester.runpytest_subprocess(*_PLUGIN)
    shifted = pytester.runpytest_subprocess(*_PLUGIN, "--clock-at=2031-06-07T08:09:10+00:00")

    plain.assert_outcomes(failed=1)
    shifted.assert_outcomes(passed=1)


def test_the_shifted_clock_keeps_ticking(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import time
        from datetime import UTC, datetime

        def test_the_clock_moves():
            first = datetime.now(UTC)
            time.sleep(0.05)
            assert datetime.now(UTC) > first
        """
    )

    pytester.runpytest_subprocess(*_PLUGIN, "--clock-at=2031-06-07T08:09:10+00:00").assert_outcomes(
        passed=1
    )


def test_a_failure_outside_the_baseline_fails_the_run(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=_TWO_FAILURES)
    baseline = pytester.makefile(".txt", baseline="test_inner.py::test_a\n")

    result = pytester.runpytest_subprocess(
        *_PLUGIN, "--clock-at=2031-06-07T08:09:10+00:00", f"--clock-baseline={baseline}"
    )

    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["NEW test_inner.py::test_b"])
    result.stdout.no_fnmatch_line("NEW test_inner.py::test_a")


def test_failures_that_are_all_in_the_baseline_pass_and_a_fixed_entry_is_named(
    pytester: pytest.Pytester,
) -> None:
    test_file = pytester.makepyfile(test_inner=_TWO_FAILURES)
    name = test_file.name
    baseline = pytester.makefile(
        ".txt",
        baseline=f"{name}::test_a\n{name}::test_b\n{name}::test_c\n# a comment\n\n",
    )
    report = pytester.path / "failed.txt"

    result = pytester.runpytest_subprocess(
        *_PLUGIN,
        "--clock-at=2031-06-07T08:09:10+00:00",
        f"--clock-baseline={baseline}",
        f"--clock-report={report}",
    )

    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines([f"FIXED (delete it from the baseline) {name}::test_c"])
    assert report.read_text() == f"{name}::test_a\n{name}::test_b\n"


def test_without_a_baseline_a_failure_is_still_a_failure(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=_TWO_FAILURES)

    result = pytester.runpytest_subprocess(*_PLUGIN, "--clock-at=2031-06-07T08:09:10+00:00")

    assert result.ret == pytest.ExitCode.TESTS_FAILED


def test_the_ratchet_holds_under_xdist_workers(pytester: pytest.Pytester) -> None:
    test_file = pytester.makepyfile(test_inner=_TWO_FAILURES)
    baseline = pytester.makefile(".txt", baseline=f"{test_file.name}::test_a\n")

    result = pytester.runpytest_subprocess(
        *_PLUGIN, "-n", "2", "--clock-at=2031-06-07T08:09:10+00:00", f"--clock-baseline={baseline}"
    )

    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines([f"NEW {test_file.name}::test_b"])
