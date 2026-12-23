# meiva:note
# The two structure budgets as the gate reports them: what counts as a directory entry for the
# 20-entry cap, and which files the band below the file ceiling may name.

from __future__ import annotations

import ast
import os
import pathlib
import shutil
import subprocess
import sys

import pytest
from meizel.api import tracked_children

from base.host.proc import run_bounded
from scripts.lint import code_structure as lcs


def _git(root: pathlib.Path, *args: str) -> None:
    result = run_bounded(
        ["git", "-C", str(root), *args], timeout=30, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(autouse=True)
def _isolated_repo(tmp_path: pathlib.Path) -> None:
    """Every main() call scans only its own temporary root."""
    for args in (
        ("init", "--quiet"),
        ("config", "user.name", "Structure gate test"),
        ("config", "user.email", "structure-test@example.invalid"),
        ("-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty", "-m", "Base"),
    ):
        _git(tmp_path, *args)


def test_a_meizel_manifest_is_not_a_directory_entry() -> None:
    listing = "".join(f"pkg/m{i}.py\0" for i in range(3)) + "pkg/meizel.toml\0meizel.toml\0"
    children = tracked_children(listing)
    assert children["pkg"] == {"m0.py", "m1.py", "m2.py"}
    assert children[""] == {"pkg"}


def _track(*paths: pathlib.Path) -> None:
    result = run_bounded(
        ["git", "-C", str(paths[0].parent), "add", "--", *(str(path) for path in paths)],
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("directory", "count"), [("docs", 20), ("tests", 21)])
def test_every_tracked_directory_has_the_same_cap(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    directory: str,
    count: int,
) -> None:
    folder = tmp_path / directory
    folder.mkdir(parents=True)
    for index in range(count):
        (folder / f"entry_{index}.md").write_text("Documentation.\n", encoding="utf-8")
    _track(folder)

    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == int(
        count > 20
    )
    output = capsys.readouterr().out
    assert (f"{directory}: directory has 21 direct entries" in output) == (count > 20)


@pytest.mark.parametrize(
    "extension",
    [
        ".md",
    ],
)
def test_changed_files_of_every_suffix_check_their_directory(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], extension: str
) -> None:
    folder = tmp_path / "docs"
    folder.mkdir()
    for index in range(20):
        (folder / f"entry_{index}.md").write_text("Documentation.\n", encoding="utf-8")
    changed = folder / f"extra{extension}"
    changed.write_bytes(b"x = 1\n")
    _track(folder)

    assert (
        lcs.main(
            ["--only", str(changed)],
            repo_root=tmp_path,
            comparison_base="HEAD",
            parse_ast=ast.parse,
        )
        == 1
    )
    assert "docs: directory has 21 direct entries" in capsys.readouterr().out


def test_root_can_exceed_the_cap_but_its_child_cannot(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for index in range(21):
        (tmp_path / f"root_{index}.md").write_text("Root.\n", encoding="utf-8")
    _track(*(tmp_path.glob("root_*.md")))
    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""
    folder = tmp_path / "docs"
    folder.mkdir()
    for index in range(21):
        (folder / f"entry_{index}.md").write_text("Child.\n", encoding="utf-8")
    _track(*(tmp_path.glob("root_*.md")), folder)

    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert "docs: directory has 21 direct entries" in output
    assert "root_" not in output


def test_untracked_local_artifacts_do_not_add_slots(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "docs"
    folder.mkdir()
    for index in range(20):
        (folder / f"entry_{index}.md").write_text("Tracked.\n", encoding="utf-8")
    _track(folder)
    for name in (".venv", "node_modules", "__pycache__"):
        (folder / name).mkdir()
        for index in range(30):
            (folder / name / f"local_{index}.bin").write_bytes(b"\x00")

    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == 0
    assert "| directory-entries | docs | 20 | 20 | 0 | **yes** |" in capsys.readouterr().out


@pytest.mark.parametrize(
    "mode",
    [
        "exit",
    ],
)
def test_real_cli_fails_when_the_tracked_query_cannot_establish_structure(
    tmp_path: pathlib.Path, mode: str
) -> None:
    git = shutil.which("git")
    assert git is not None
    binaries = tmp_path / "bin"
    binaries.mkdir()
    shim = binaries / "git"
    output = {
        "exit": "raise SystemExit(73)",
        "truncated": "sys.stdout.write('docs/a.md')",
        "empty_path": "sys.stdout.write('\\0')",
        "dot_path": "sys.stdout.write('.\\0')",
    }[mode]
    shim.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        f"if 'ls-files' in sys.argv:\n    {output}\n    raise SystemExit(0)\n"
        f"os.execv({git!r}, [{git!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    shim.chmod(0o700)
    environment = {
        **os.environ,
        "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
        "LINT_STRUCTURE_BASELINE_BASE": "HEAD",
    }
    result = subprocess.run(
        [".venv/bin/python", "scripts/lint/code_structure.py"],
        cwd=pathlib.Path(lcs.__file__).parents[2],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "cannot read tracked directory structure" in result.stderr
    assert "directory has" not in result.stdout
