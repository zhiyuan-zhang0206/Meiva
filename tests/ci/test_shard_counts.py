"""scripts/ci/shard_counts.py and the workflow steps that run it.

CI's shards run `pytest -q`, so nothing in a job log says which tests ran. The shard
step counts the JUnit report pytest already wrote, per tests/ directory; one light job adds
the shards up and compares the total with the previous queue run's. These tests pin the
counting, the comparison and the wiring, and lock the assumption everything rests on:
with `-o junit_family=xunit1`, pytest writes each testcase's rootdir-relative `file`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from scripts.ci import shard_counts


def _junit(path: Path, *cases: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '<?xml version="1.0"?><testsuites><testsuite name="pytest">'
        + "".join(cases)
        + "</testsuite></testsuites>",
        encoding="utf-8",
    )
    return path


def _case(file: str, name: str = "test_it", outcome: str = "") -> str:
    return f'<testcase classname="c" name="{name}" file="{file}">{outcome}</testcase>'


# ── counting ────────────────────────────────────────────────────────────────


def test_a_test_file_is_counted_under_its_tests_directory() -> None:
    assert (
        shard_counts.bucket_of("meiva/support/packages/tests/area/test_b.py")
        == "meiva/support/packages/tests"
    )


def test_junit_counts_tests_skips_and_failures_per_directory(tmp_path: Path) -> None:
    report = _junit(
        tmp_path / "r.xml",
        _case("tests/components/agent/test_a.py", "test_1"),
        _case("tests/components/agent/test_a.py", "test_2[x]", "<skipped/>"),
        _case("tests/components/agent/test_b.py", "test_3", "<failure/>"),
        _case("meiva/support/packages/tests/test_c.py", "test_4", "<error/>"),
    )
    assert shard_counts.count_junit(report) == {
        "tests": 4,
        "skipped": 1,
        "failed": 2,
        "buckets": {"tests/components/agent": 3, "meiva/support/packages/tests": 1},
    }


def test_real_pytest_writes_the_rootdir_relative_file_the_count_relies_on(tmp_path: Path) -> None:
    """Locks the assumption: a package's test and a top-level one, parametrized, under importlib."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = ["--import-mode=importlib"]\n', encoding="utf-8"
    )
    body = textwrap.dedent(
        """
        import pytest

        @pytest.mark.parametrize("n", [1, 2, 3])
        def test_it(n) -> None:
            pass
        """
    )
    for rel in ("tests/components/agent/test_a.py", "base/pkg/tests/area/test_b.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(body, encoding="utf-8")
    report = tmp_path / "tmp" / "junit-x.xml"
    subprocess.run(  # noqa: S603 - our own interpreter, synthetic paths
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--junit-xml={report}",
            "-o",
            "junit_family=xunit1",
            "tests",
            "base",
        ],
        cwd=tmp_path,
        capture_output=True,
        check=True,
    )
    assert shard_counts.count_junit(report)["buckets"] == {
        "tests/components/agent": 3,
        "base/pkg/tests": 3,
    }


# ── the shard step ──────────────────────────────────────────────────────────


def test_the_shard_step_counts_the_last_attempt_and_writes_log_summary_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    _junit(tmp_path / "tmp/junit-backend-shard-3-a1.xml", _case("tests/components/agent/test_a.py"))
    _junit(
        tmp_path / "tmp/junit-backend-shard-3-a2.xml",
        _case("tests/components/agent/test_a.py", "test_1"),
        _case("tests/components/agent/test_a.py", "test_2"),
        _case("meiva/support/packages/tests/test_c.py"),
    )
    out = tmp_path / "tmp/shard-counts-3.json"
    argv = [
        "shard",
        "--group",
        "3",
        "--junit",
        str(tmp_path / "tmp" / "junit-backend-shard-3-a*.xml"),
    ]
    assert shard_counts.main([*argv, "--out", str(out), "--summary", str(summary)]) == 0
    assert json.loads(out.read_text()) == {
        "group": "3",
        "tests": 3,
        "skipped": 0,
        "failed": 0,
        "buckets": {"tests/components/agent": 2, "meiva/support/packages/tests": 1},
    }
    log = capsys.readouterr().out
    assert "shard 3: 3 tests executed" in log
    assert "junit-backend-shard-3-a2.xml" in log
    assert "| tests/components/agent | 2 |" in summary.read_text()


def test_a_shard_that_executed_too_few_tests_fails_after_writing_its_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Zero tests is what a broken `testpaths` or a deselecting marker produces, and the
    uploader reads it as a green run."""
    _junit(tmp_path / "junit-1-a1.xml")
    out = tmp_path / "c.json"
    argv = ["shard", "--group", "1", "--junit", str(tmp_path / "junit-1-a*.xml"), "--out", str(out)]
    with pytest.raises(SystemExit, match="executed 0 tests, fewer than the 1 it must"):
        shard_counts.main([*argv, "--min-tests", "1"])
    assert json.loads(out.read_text())["tests"] == 0  # the counts are still there to read
    assert "shard 1: 0 tests executed" in capsys.readouterr().out
    assert shard_counts.main(argv) == 0  # no floor: an empty bucket is fine
    _junit(tmp_path / "junit-1-a2.xml", _case("tests/components/agent/test_a.py"))
    assert shard_counts.main([*argv, "--min-tests", "1"]) == 0


# ── the total ───────────────────────────────────────────────────────────────


def _counts(directory: Path, group: str, buckets: dict[str, int], skipped: int = 0) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "group": group,
        "tests": sum(buckets.values()),
        "skipped": skipped,
        "failed": 0,
        "buckets": buckets,
    }
    (directory / f"shard-counts-{group}.json").write_text(json.dumps(payload), encoding="utf-8")


def _baseline(path: Path, buckets: dict[str, int]) -> Path:
    payload = {"tests": sum(buckets.values()), "buckets": buckets, "sha": "a" * 40, "run_id": "77"}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_the_total_adds_the_shards_up_and_shows_what_moved_against_the_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    counts = tmp_path / "counts"
    _counts(counts, "1", {"tests/components/base": 100, "tests/components/agent": 50}, skipped=2)
    _counts(counts, "serial", {"tests/components/base": 10})
    baseline = _baseline(
        tmp_path / "b.json", {"tests/components/base": 210, "tests/components/agent": 50}
    )
    out = tmp_path / "out.json"
    argv = ["total", "--dir", str(counts), "--expected", "1 serial", "--baseline", str(baseline)]
    summary = tmp_path / "summary.md"
    identity = ["--sha", "b" * 40, "--run-id", "88", "--summary", str(summary)]
    assert shard_counts.main([*argv, "--out", str(out), *identity]) == 0
    log = capsys.readouterr().out
    assert "CI executed 160 backend tests (2 skipped), from 2/2 count files" in log
    assert "against queue aaaaaaaaa (run 77): 260 -> 160 (-100)" in log
    assert "tests/components/base" in log
    assert "-100" in log
    assert (
        "tests/components/agent" not in log.split("against queue")[1]
    )  # unchanged directories are silent
    recorded = object_of(json.loads, out.read_text())
    assert is_object_dict(recorded)
    assert recorded["buckets"] == {"tests/components/base": 110, "tests/components/agent": 50}
    assert (recorded["sha"], recorded["run_id"]) == ("b" * 40, "88")
    assert "against queue aaaaaaaaa" in summary.read_text()
    assert "| tests/components/base | 110 |" in summary.read_text()


def test_a_missing_count_file_marks_the_total_incomplete_and_records_no_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    counts = tmp_path / "counts"
    _counts(counts, "1", {"tests/components/base": 5})
    baseline = _baseline(tmp_path / "b.json", {"tests/components/base": 5})
    out = tmp_path / "out.json"
    argv = ["total", "--dir", str(counts), "--expected", "1 2", "--baseline", str(baseline)]
    assert shard_counts.main([*argv, "--out", str(out)]) == 0  # informational: never a failure
    log = capsys.readouterr().out
    assert "INCOMPLETE: no count file for 2" in log
    assert "against queue" not in log
    assert not out.exists()


# ── the leak guard's findings ───────────────────────────────────────────────


def _guarded(file: str, name: str, *props: tuple[str, str]) -> str:
    """A testcase carrying the leak guard's JUnit properties."""
    body = "".join(f'<property name="{key}" value="{value}"/>' for key, value in props)
    return _case(file, name, f"<properties>{body}</properties>")


def test_the_shard_step_reports_the_findings_and_still_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _junit(
        tmp_path / "junit-1-a1.xml",
        _guarded("tests/a/test_x.py", "test_1", ("leak_guard", "env: MEIVA_X was added")),
        _guarded("tests/a/test_x.py", "test_2", ("leak_guard_fault", "compare: OSError: gone")),
    )
    out = tmp_path / "c.json"
    argv = ["shard", "--group", "1", "--junit", str(tmp_path / "junit-1-a*.xml"), "--out", str(out)]
    assert shard_counts.main([*argv, "--min-tests", "1"]) == 0
    assert "leak guard: 1 leak finding(s) in 1 test(s), 1 guard fault(s)" in capsys.readouterr().out
    written = object_of(json.loads, out.read_text())
    assert is_object_dict(written)
    leaks = written["leaks"]
    faults = written["faults"]
    assert is_object_list(leaks) and is_object_dict(leaks[0])
    assert is_object_list(faults) and is_object_dict(faults[0])
    assert leaks[0]["test"] == "tests/a/test_x.py::test_1"
    assert faults[0]["kind"] == "compare"
