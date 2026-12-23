import subprocess
from pathlib import Path

from meiva.support.packages.skills.project_roots import git_root, project_skill_roots


def _make_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)


def test_git_root_returns_root_for_git_dir(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    _make_git_repo(root)
    sub = root / "src"
    sub.mkdir()

    assert git_root(sub) == root.resolve()


def test_git_root_reresolves_after_git_init(tmp_path: Path):
    d = (tmp_path / "later-repo").resolve()
    d.mkdir()
    assert git_root(d) is None
    _make_git_repo(d)
    assert git_root(d) == d


def test_project_skill_roots_agents_joins_claude_meiva(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    _make_git_repo(root)
    assert project_skill_roots(root) == []

    (root / ".agents" / "skills").mkdir(parents=True)
    assert project_skill_roots(root) == [root / ".agents" / "skills"]

    (root / ".claude" / "skills").mkdir(parents=True)
    assert project_skill_roots(root) == [root / ".claude" / "skills", root / ".agents" / "skills"]
