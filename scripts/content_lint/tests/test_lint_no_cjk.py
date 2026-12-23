"""Public entry contract for the repository language gate."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.content_lint import lint_no_cjk as gate


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Use a real Git index for default scans without changing the checkout."""
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    return tmp_path


def _write(repo: Path, rel: str, content: str | bytes) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    "character",
    [
        "\u4e2d",
        "\uff0c",
    ],
)
def test_cjk_line_is_reported(
    repo: Path, capsys: pytest.CaptureFixture[str], character: str
) -> None:
    _write(repo, "docs/guide.md", f"# Guide\n  {character} text  \n")
    assert gate.main(["docs/guide.md"], repo_root=repo) == 1
    output = capsys.readouterr()
    assert (
        output.out == f"docs/guide.md:2: U+{ord(character):04X} {character!r} | {character} text\n"
    )
    assert "Raw CJK found" in output.err


@pytest.mark.parametrize(
    "content",
    [
        "All English.\n",
        "\x00\u4e2d",
    ],
)
def test_clean_or_binary_file_passes(
    repo: Path, capsys: pytest.CaptureFixture[str], content: str | bytes
) -> None:
    _write(repo, "assets/data.txt", content)
    assert gate.main(["assets/data.txt"], repo_root=repo) == 0
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "rel",
    [
        "frontend/locales/zh/app.json",
    ],
)
def test_content_is_scanned(repo: Path, rel: str) -> None:
    _write(repo, rel, "\u4e2d\n")
    assert gate.main([rel], repo_root=repo) == 1


def test_default_scan_uses_git_index_order_and_reports_each_line(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "docs/z.md", "clean\n  \u4e2d first  \n\u6587 second\n")
    _write(repo, "docs/a.md", "\u65e5 later\n")
    _write(repo, "untracked.txt", "\u4e2d ignored\n")
    subprocess.run(["git", "add", "docs/z.md", "docs/a.md"], cwd=repo, check=True)
    assert gate.main([], repo_root=repo) == 1
    assert capsys.readouterr().out == (
        "docs/a.md:1: U+65E5 '\u65e5' | \u65e5 later\n"
        "docs/z.md:2: U+4E2D '\u4e2d' | \u4e2d first\n"
        "docs/z.md:3: U+6587 '\u6587' | \u6587 second\n"
    )
    _write(repo, "docs/a.md", "clean\n")
    _write(repo, "docs/z.md", "clean\n")
    assert gate.main([], repo_root=repo) == 0
    assert capsys.readouterr() == ("", "")


def test_missing_target_fails_before_scanning_existing_targets(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "bad.txt", "\u4e2d\n")
    for args in (["typo.txt"], [str(repo / "typo.txt")], ["bad.txt", "typo.txt"]):
        assert gate.main(args, repo_root=repo) == 1
        output = capsys.readouterr()
        assert output.out == ""
        assert "target path(s) not found" in output.err
        assert "typo.txt" in output.err
