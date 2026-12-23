# meiva:note
# Unit tests for scripts/lint/diagnostics/no_ambient_fallback.py: callee ambient fallback detection,
# Diagnostic-as-Prompt formatting, and CLI handling.

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts.lint import code_structure as lcs
from scripts.lint.diagnostics import no_ambient_fallback as naf


def test_or_fallback_to_datetime_now_is_flagged() -> None:
    code = """
from datetime import datetime

def send_event(now: datetime | None = None):
    now = now or datetime.now()
"""
    tree = ast.parse(code)
    violations = naf.violations(tree, "app/events.py")
    assert len(violations) == 1
    line, message = violations[0]
    assert line == 5
    assert "ambient fallback for parameter 'now' to datetime.now() is forbidden" in message
    assert "code-placement-and-purity.md#L55" in message
    assert "Defaults on parameters are reserved for pure constants" in message
    assert "Pass the value explicitly from the composition root instead" in message


def test_non_ambient_fallback_is_clean() -> None:
    code = """
def process(items: list | None = None, limit: int | None = None, label: str | None = None):
    items = items or []
    limit = limit if limit is not None else 100
    if label is None:
        label = "default"
    return items, limit, label
"""
    tree = ast.parse(code)
    assert naf.violations(tree, "app/clean.py") == []


def test_test_paths_are_exempt() -> None:
    code = """
from datetime import datetime

def helper(now: datetime | None = None):
    now = now or datetime.now()
"""
    tree = ast.parse(code)
    assert naf.violations(tree, "meiva_meta_harness/tests/services/test_support.py") == []
    assert naf.violations(tree, "tests/unit/test_clock.py") == []


def test_check_file_and_main_cli(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean.py"
    clean_file.write_text("def f(x: int = 1): return x\n", encoding="utf-8")

    dirty_file = tmp_path / "dirty.py"
    dirty_file.write_text(
        "import os\ndef f(env=None):\n    env = env or os.environ\n", encoding="utf-8"
    )

    assert naf.check_file(clean_file, tmp_path) == []
    violations = naf.check_file(dirty_file, tmp_path)
    assert len(violations) == 1

    assert naf.main(["--only"]) == 0
    assert naf.main([str(clean_file)], repo_root=tmp_path) == 0
    assert naf.main([str(dirty_file)], repo_root=tmp_path) == 1


@pytest.mark.parametrize(
    ("filename", "is_split"),
    [
        ("foo_part1.py", True),
        ("helpers.py", True),
        ("foo_helpers.py", False),
    ],
)
def test_is_shallow_split_filename(filename: str, is_split: bool) -> None:
    assert lcs.is_shallow_split_filename(filename) is is_split


def test_check_shallow_split_exempts_test_paths() -> None:
    assert lcs.check_shallow_split("meiva_harness/agent/tests/test_compact_part2.py") is None
    assert (
        lcs.check_shallow_split("meiva_meta_harness/agent_host/daemon/tests/_health_helpers.py")
        is None
    )
    assert lcs.check_shallow_split("meiva_meta_harness/tests/services/helpers.py") is None
