from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MEIZEL_PUSH = ROOT / "scripts/hooks/prepush-meizel.sh"


# meiva:note
# Fixed git argv against a fixture repository the test owns.
def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)  # noqa: S603


def commit(root: Path, message: str) -> None:
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", message)


def _init_probe_repo(path: Path) -> None:
    git(path, "init", "-q")
    git(path, "config", "user.email", "t@example.com")
    git(path, "config", "user.name", "Test")


def _commit_all(path: Path, message: str) -> None:
    git(path, "add", "-A")
    commit(path, message)


def _init_repo_with_origin_main(path: Path) -> None:
    _init_probe_repo(path)
    (path / "README.md").write_text("base\n")
    _commit_all(path, "base")
    git(path, "update-ref", "refs/remotes/origin/main", "HEAD")


def _run_meizel(repo: Path) -> subprocess.CompletedProcess[str]:
    # meiva:note
    # The command has fixed argv and paths owned by this throwaway repository.
    return subprocess.run(  # noqa: S603
        ["bash", str(MEIZEL_PUSH)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def _meizel_probe(repo: Path) -> Path:
    probe = repo / ".venv/bin/python"
    probe.parent.mkdir(parents=True)
    probe.write_text(
        f"#!{sys.executable}\nimport json, pathlib, sys\n"
        "with pathlib.Path('calls.jsonl').open('a') as stream:\n"
        "    stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
    )
    probe.chmod(0o755)
    (repo / ".gitignore").write_text(".venv/\ncalls.jsonl\n")
    return repo / "calls.jsonl"


@pytest.mark.parametrize("path", ["notes.md"])
def test_meizel_push_skips_a_branch_without_rule_inputs(tmp_path: Path, path: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo_with_origin_main(repo)
    log = _meizel_probe(repo)
    (repo / path).write_text("changed\n")
    _commit_all(repo, "unrelated input")
    result = _run_meizel(repo)
    assert result.returncode == 0
    assert not log.exists()
    assert "skipping meizel" in result.stdout


@pytest.mark.parametrize("path", ["run.py", "settings.yaml"])
@pytest.mark.parametrize("change", ["delete", "rename"])
def test_meizel_push_routes_actual_paths_including_deleted_and_renamed(
    tmp_path: Path, path: str, change: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_probe_repo(repo)
    log = _meizel_probe(repo)
    target = repo / path
    target.write_text("original\n")
    _commit_all(repo, "base input")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    if change == "delete":
        target.unlink()
    else:
        target.rename(target.with_name("renamed.txt"))
    _commit_all(repo, change)
    result = _run_meizel(repo)
    assert result.returncode == 0, result.stderr
    expected = (
        ["-m", "scripts.hooks.meizel_run"]
        if path.endswith(".py")
        else ["-m", "meizel", "check", "--changed", f"./{path}"]
    )
    assert [json.loads(row) for row in log.read_text().splitlines()] == [expected]


def test_meizel_push_rejects_an_unknown_range(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_probe_repo(repo)
    log = _meizel_probe(repo)
    result = _run_meizel(repo)
    assert result.returncode != 0
    assert "requires local origin/main" in result.stderr
    assert not log.exists()
