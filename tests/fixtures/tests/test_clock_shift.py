from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.fixtures.clock_shift import (
    NIGHTLY_POINTS,
    added_entries,
    main,
    nightly_instants,
    resolve_clock_at,
)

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


@pytest.mark.parametrize("workers", [[], ["-n", "2"]])
def test_a_collection_error_is_never_hidden_by_an_empty_baseline(
    pytester: pytest.Pytester, workers: list[str]
) -> None:
    pytester.makepyfile(test_ok="def test_ok(): pass\n")
    pytester.makepyfile(test_broken="import module_that_does_not_exist\n")
    baseline = pytester.makefile(".txt", baseline="# nothing is allowed\n")

    result = pytester.runpytest_subprocess(
        *_PLUGIN, *workers, "--clock-at=2031-06-07T08:09:10+00:00", f"--clock-baseline={baseline}"
    )

    assert result.ret != pytest.ExitCode.OK


def test_a_renamed_or_reparametrised_test_is_a_new_failure(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        test_inner="""
        import pytest

        @pytest.mark.parametrize("case", ["renamed"])
        def test_a(case): assert False
        """
    )
    baseline = pytester.makefile(".txt", baseline="test_inner.py::test_a[old]\n")

    result = pytester.runpytest_subprocess(
        *_PLUGIN, "--clock-at=2031-06-07T08:09:10+00:00", f"--clock-baseline={baseline}"
    )

    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["NEW test_inner.py::test_a[[]renamed[]]"])


def test_only_added_baseline_entries_are_a_ratchet_violation() -> None:
    base = "# header\na.py::t1\na.py::t2\n"

    assert added_entries(base, "a.py::t1\n") == []
    assert added_entries(base, "a.py::t1\na.py::t2\na.py::t3[x]\n# note\n") == ["a.py::t3[x]"]
    assert added_entries(base, "a.py::t1\na.py::t2\n") == []


def test_the_ratchet_command_exits_non_zero_on_an_addition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base.txt"
    head = tmp_path / "head.txt"
    base.write_text("a.py::t1\n", encoding="utf-8")
    head.write_text("a.py::t1\nb.py::t2\n", encoding="utf-8")

    assert main(["ratchet", str(base), str(head)]) == 1
    assert "ADDED b.py::t2" in capsys.readouterr().out
    head.write_text("", encoding="utf-8")
    assert main(["ratchet", str(base), str(head)]) == 0
    assert main(["ratchet", str(base)]) == 2


@pytest.mark.parametrize("workers", [[], ["-n", "2"]])
def test_a_collector_listed_in_the_baseline_is_still_red(
    pytester: pytest.Pytester, workers: list[str]
) -> None:
    pytester.makepyfile(test_broken="import module_that_does_not_exist\n")
    baseline = pytester.makefile(".txt", baseline="test_broken.py\n")

    result = pytester.runpytest_subprocess(
        *_PLUGIN, *workers, "--clock-at=2031-06-07T08:09:10+00:00", f"--clock-baseline={baseline}"
    )

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["NEW test_broken.py"])


def test_the_nightly_points_resolve_to_absolute_instants_once() -> None:
    now = _utc("2026-12-04T10:00:00+00:00")

    instants = nightly_instants(lambda: now)

    assert set(instants) == set(NIGHTLY_POINTS)
    assert instants["los-angeles-after-midnight"] == "2026-12-05T08:30:00+00:00"
    assert instants["los-angeles-evening"] == "2026-12-05T07:30:00+00:00"
    assert instants["utc-after-midnight"] == "2026-12-05T00:30:00+00:00"
    assert instants["shanghai-evening"] == "2026-12-04T15:30:00+00:00"
    assert all(datetime.fromisoformat(value) > now for value in instants.values())


def test_the_nightly_workflow_matrix_is_exactly_the_points_the_plugin_resolves() -> None:
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / ".github/workflows/clock-shift.yml").read_text()
    )

    assert workflow["jobs"]["shard"]["strategy"]["matrix"]["point"] == list(NIGHTLY_POINTS)


def test_the_nightly_workflow_runs_only_on_main_and_takes_no_ref_override() -> None:
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / ".github/workflows/clock-shift.yml").read_text()
    )

    assert workflow[True]["workflow_dispatch"] is None
    assert workflow["jobs"]["plan"]["if"] == "${{ github.ref == 'refs/heads/main' }}"
