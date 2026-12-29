"""What the CI adapter verifies before a cache plan may omit tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ci.test_cache_evidence import active_selection
from scripts.ci.test_cache_shadow import static_shard_reports


def test_partial_retry_uses_latest_evidence_once_per_shard(tmp_path: Path) -> None:
    prefix = "static-pass-42-2-"
    stale = tmp_path / "static-pass-42-1-1-3.xml"
    older = tmp_path / "static-pass-42-2-2-1.xml"
    failed = tmp_path / "failed-static-pass-42-2-3-1.xml"
    empty = tmp_path / "static-pass-42-2-3-2.selection.json"
    for path in (stale, older, failed, empty):
        path.touch()
    assert static_shard_reports(tmp_path, prefix, 3) == {
        1: failed,
        2: tmp_path / "static-pass-42-2-3-2.xml",
    }


@pytest.mark.parametrize(
    ("decision", "same_files", "dirty", "same_snapshot", "same_invocation", "expected"),
    [
        ("SELECTED", True, False, True, True, True),
        ("FULL", True, False, True, True, False),
        ("SELECTED", False, False, True, True, False),
        ("SELECTED", True, True, True, True, False),
        ("SELECTED", True, False, False, True, False),
        ("SELECTED", True, False, True, False, False),
    ],
)
def test_active_only_accepts_the_exact_run_list_at_its_runner_boundary(
    decision: str,
    same_files: bool,
    dirty: bool,
    same_snapshot: bool,
    same_invocation: bool,
    expected: bool,
) -> None:
    plan: dict[str, object] = {
        "decision": decision,
        "run": ["tests/test_case.py"],
        "snapshot": "tree",
        "invocation": "command",
    }
    boundary: dict[str, object] = {
        "dirty": dirty,
        "snapshot": "tree" if same_snapshot else "other",
        "invocation": "command" if same_invocation else "other",
    }
    files = ["tests/test_case.py"] if same_files else []
    assert active_selection(plan, files, boundary) is expected
