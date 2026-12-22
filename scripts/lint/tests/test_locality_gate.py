"""Locality gate wiring through lcs.main()."""

from __future__ import annotations

import ast
import pathlib
import subprocess

import pytest

from scripts.lint import code_structure as lcs
from scripts.rules.owners import decisions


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
    """An explicit repo root with a comparison commit."""
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "Comparison commit")
    return tmp_path


def test_a_docs_twin_does_not_change_a_clean_module_owner(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(_repo, "base/db.py", "def _restore(): ...\n")
    _write(_repo, "base/user.py", "from base.db import _restore\n")
    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 0
    _write(_repo, "base/db/db.meiva.okf.md", "# docs\n")
    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""


# meiva:note
# A bypass line names the site, the decision and the repair (asserted above); the reason it is
# printed with, what the site now owns and the rule's document make the failure a handover rather
# than a label. Asserted on fragments, so the wording stays free to change.


# meiva:note
# Presence is a filesystem fact, not a decode: an exempted module that exists but is not UTF-8 still
# counts as present, so a stale exemption is reported as a deletion rather than as a read failure.
def test_existing_files_counts_an_undecodable_allowed_module(tmp_path: pathlib.Path) -> None:
    binary = tmp_path / "ops" / "binary.py"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"\xff\xfe not utf-8")
    decision = decisions.Decision(
        owners=frozenset(),
        find=lambda _tree, _roots: [],
        fix="use the owner",
        why="one owner keeps the posture",
        allowed={
            "ops/binary.py": "historical exemption",
            "ops/gone.py": "historical exemption",
        },
    )

    assert lcs.existing_files(tmp_path, {"fake-decision": decision}) == {"ops/binary.py"}
