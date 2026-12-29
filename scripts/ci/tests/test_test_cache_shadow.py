"""Whole-lane shadow results from the JUnit files already written by static pytest."""

from __future__ import annotations

from pathlib import Path

from scripts.ci.test_cache_shadow import junit_durations, shadow_summary, static_shard_reports


def _receipt(root: Path, name: str) -> Path:
    path = root / f"{name}.xml"
    _ = path.write_text("<testsuite/>", encoding="utf-8")
    return path


def test_partial_retry_uses_latest_evidence_once_per_shard(tmp_path: Path) -> None:
    prefix = "static-pass-42-2-"
    _ = _receipt(tmp_path, "static-pass-42-1-1-3")
    _ = _receipt(tmp_path, "static-pass-42-2-2-1")
    failed = _receipt(tmp_path, "failed-static-pass-42-2-3-1")
    _ = _receipt(tmp_path, "failed-static-pass-42-2-2-2")
    passed = _receipt(tmp_path, "static-pass-42-2-3-2")

    reports = static_shard_reports(tmp_path, prefix, 3)

    assert [(report.junit, report.validated) for report in reports] == [
        (failed, False),
        (passed, True),
    ]


def test_durations_add_cases_from_the_same_file_across_shards(tmp_path: Path) -> None:
    first = tmp_path / "first.xml"
    _ = first.write_text(
        """<testsuites><testsuite>
        <testcase file="./tests/test_shared.py" time="1.25"/>
        <testcase file="tests/test_other.py" time="8.0"/>
        </testsuite></testsuites>""",
        encoding="utf-8",
    )
    second = tmp_path / "second.xml"
    _ = second.write_text(
        """<testsuite>
        <testcase file="tests/test_shared.py" time="0.5"/>
        <testcase name="collection error"><error/></testcase>
        </testsuite>""",
        encoding="utf-8",
    )

    assert junit_durations([first, second]) == {
        "tests/test_shared.py": 1.75,
        "tests/test_other.py": 8.0,
    }


def test_summary_highlights_false_positives_and_incomplete_evidence() -> None:
    report: dict[str, object] = {
        "would_skip": 3,
        "would_skip_failed": ["tests/test_changed.py"],
        "would_skip_not_run": ["tests/test_missing.py"],
        "unbounded": {"dynamic-read": 2, "unknown-module": 5},
        "uncacheable": {"marker": 2},
        "saved_seconds": 1.75,
    }
    summary = shadow_summary(8, report, 4, 5)

    assert "JUnit reports: 4/5" in summary
    assert "| Static files planned | 8 |" in summary
    assert "| Skippable | 3 (37.5%) |" in summary
    assert "| False positives | **1** |" in summary
    assert "| Skippable files absent from JUnit | 1 |" in summary
    assert "tests/test_changed.py" in summary
    assert "| Unbounded | 7 |" in summary
    assert "unknown-module (5), dynamic-read (2)" in summary
    assert "| Uncacheable | 2 |" in summary
    assert "| Estimated testcase seconds saved | 1.75 |" in summary
