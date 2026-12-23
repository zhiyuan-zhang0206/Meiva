# meiva:note
# End-to-end coverage of the ambient-state rule (Rule 9) through lcs.main(): a new site fails.
# Rule semantics live in the checker's own tests (scripts.rules.state.ambient_state).

from __future__ import annotations

import ast
import pathlib
import subprocess

import pytest

from scripts.lint import code_structure as lcs


def _write(root: pathlib.Path, name: str, content: str) -> pathlib.Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _git(root: pathlib.Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 — arguments are fixed test commands, never external input.
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Structure gate test",
            "-c",
            "user.email=structure-test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "Comparison commit")
    return tmp_path


def test_a_new_ambient_site_fails_with_its_rule_and_the_way_out(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(_repo, "base/state.py", "_REGISTRY = {}\n")

    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert "base/state.py:1:" in output
    assert "`ambient-container` `_REGISTRY`" in output
    assert "inject what is read to decide" in output
