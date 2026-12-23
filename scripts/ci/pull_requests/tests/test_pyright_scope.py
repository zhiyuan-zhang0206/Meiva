# meiva:note
# pull_requests/pyright_scope.py keeps the impacted pyright run inside the full run's scope.

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ci.pull_requests import pyright_scope

_PYPROJECT = """\
[tool.pyright]
include = ["base", "scripts", "tests"]
exclude = [
    "**/__pycache__",
    "base/skills/*/*/references",
]
"""


def test_paths_under_an_include_root_are_kept_and_the_rest_dropped() -> None:
    kept, skipped = pyright_scope.filter_paths(
        [
            "base/x.py",
            "scripts/ci/y.py",
            "tests/z.py",
            "schedules/jobs/entry.py",
            "assets/24-hour-ops/ops_patrol.py",
            "basement/w.py",
        ],
        _PYPROJECT,
    )
    assert kept == ["base/x.py", "scripts/ci/y.py", "tests/z.py"]
    assert skipped == [
        "schedules/jobs/entry.py",
        "assets/24-hour-ops/ops_patrol.py",
        "basement/w.py",
    ]


def test_an_exclude_glob_drops_what_it_matches_and_everything_below() -> None:
    kept, skipped = pyright_scope.filter_paths(
        [
            "base/a/__pycache__/m.py",
            "base/skills/web/ai/references/example.py",
            "base/skills/web/ai/scripts/run.py",
            "base/skills/web/references/example.py",
        ],
        _PYPROJECT,
    )
    assert kept == ["base/skills/web/ai/scripts/run.py", "base/skills/web/references/example.py"]
    assert skipped == ["base/a/__pycache__/m.py", "base/skills/web/ai/references/example.py"]


def _run(stdin: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(_PYPROJECT, encoding="utf-8")
    paths = tmp_path / "impacted.txt"
    paths.write_text(stdin, encoding="utf-8")
    assert pyright_scope.main([str(paths), "--pyproject", str(pyproject)]) == 0
    captured = capsys.readouterr()
    return captured.out, captured.err


def test_the_skipped_paths_are_counted_and_listed_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out, err = _run("base/x.py\nschedules/a.py\nassets/b.py\n", tmp_path, capsys)
    assert out == "base/x.py\n"
    assert err == (
        "2 impacted module(s) outside pyright include skipped: schedules/a.py, assets/b.py\n"
    )
