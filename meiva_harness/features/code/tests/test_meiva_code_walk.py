import subprocess
from pathlib import Path

import pytest

from meiva_harness.features.code._walk import find_context_files_along_path


def _make_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)


def test_walk_in_git_repo_collects_along_path(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    _make_git_repo(root)
    sub = root / "src" / "module"
    sub.mkdir(parents=True)

    (root / "AGENTS.md").write_text("root\n")
    (sub / "AGENTS.md").write_text("module\n")

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    result = find_context_files_along_path(sub / "foo.py", home=fake_home)

    assert [str(p.parent) for p in result] == [str(root), str(sub)]


def test_walk_outside_git_and_home_returns_empty(tmp_path: Path):
    target = tmp_path / "isolated" / "foo.py"
    target.parent.mkdir(parents=True)
    target.write_text("")

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    result = find_context_files_along_path(target, home=fake_home)

    assert result == []


def test_walk_in_home_only_no_git(tmp_path: Path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    sub = fake_home / "work"
    sub.mkdir()
    (fake_home / "AGENTS.md").write_text("home\n")
    (sub / "AGENTS.md").write_text("work\n")

    result = find_context_files_along_path(sub / "foo.py", home=fake_home)

    paths = [str(p.parent) for p in result]
    assert paths == [str(fake_home), str(sub)]


@pytest.mark.skipif(
    not subprocess.run(["which", "git"], capture_output=True, check=False).stdout,
    reason="git not in PATH",
)
def test_walk_with_home_above_git_root(tmp_path: Path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    repo = fake_home / "proj"
    repo.mkdir()
    _make_git_repo(repo)
    sub = repo / "src"
    sub.mkdir()

    (fake_home / "AGENTS.md").write_text("global\n")
    (repo / "AGENTS.md").write_text("project\n")
    (sub / "AGENTS.md").write_text("module\n")

    result = find_context_files_along_path(sub / "foo.py", home=fake_home)

    paths = [str(p.parent) for p in result]
    assert paths == [str(fake_home), str(repo), str(sub)]
