# meiva:note
# The hourly shared-memory sync against a real git remote on disk. Only `gh` is faked: it keeps
# its pull requests in memory and merges them into the bare repository with a merge commit.
# meiva:link schedules/README.md

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from schedules.jobs.memory.memory_sync import MemorySyncError, sync_memory, vault_runner
from schedules.plans.memory.pr_checks import CheckVerdict, judge_checks

_MACHINE = "box"
_BRANCH = f"sync/{_MACHINE}"
_REPO = Path(__file__).resolve().parents[2]
_TEMPLATE = _REPO / "meiva_builtins" / "features" / "memory" / "template"
_PYTHON_DIR = Path(sys.executable).parent
# The guard a pool adds to the template hook: no direct commit on `main`.
_NO_MAIN = """set -euo pipefail
[ "$(git symbolic-ref --short -q HEAD)" != main ] || { echo "refusing main" >&2; exit 1; }
"""
_INDEX = "# Memory\n\n## Pointers\n\n- [t/](t/index.md) - topic\n"


def _env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }


class _World:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.env = _env(tmp_path) | {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        self.remote = tmp_path / "remote.git"
        _ = self.git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(self.remote))
        self.other = self.clone("other")
        self._add_template_hooks()
        self.push_upstream(
            {
                "memory/MEMORY.md": _INDEX,
                "memory/t/index.md": "# t\n",
                "memory/t/shared.md": "one\n",
                "memory/t/other.md": "o\n",
            }
        )
        self.vault = self.clone("vault")
        _ = self.git(self.vault, "config", "core.hooksPath", ".githooks")
        self.checks: list[dict[str, str]] = []
        self.pulls: list[int] = []

    def _add_template_hooks(self) -> None:
        _ = shutil.copytree(_TEMPLATE / ".githooks", self.other / ".githooks")
        _ = shutil.copy(_TEMPLATE / "validate.py", self.other / "validate.py")
        hook = self.other / ".githooks" / "pre-commit"
        _ = hook.write_text(hook.read_text().replace("set -euo pipefail\n", _NO_MAIN, 1))

    def branch(self) -> str:
        return self.git(self.vault, "branch", "--show-current").strip()

    def git(self, cwd: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, f"git {args}: {result.stderr}"
        return result.stdout

    def clone(self, name: str) -> Path:
        path = self.tmp / name
        _ = self.git(self.tmp, "clone", "-q", str(self.remote), str(path))
        return path

    def push_upstream(self, files: dict[str, str]) -> None:
        if self.git(self.remote, "branch", "--list", "main").strip():
            _ = self.git(self.other, "pull", "-q", "--ff-only")
        _write(self.other, files)
        _ = self.git(self.other, "add", "-A")
        _ = self.git(self.other, "commit", "-qm", "upstream")
        _ = self.git(self.other, "push", "-q", "origin", "HEAD:main")

    def published(self, ref: str, path: str) -> str:
        return self.git(self.remote, "show", f"{ref}:{path}")

    def merge_pull(self) -> None:
        _ = self.git(self.other, "fetch", "-q", "origin")
        _ = self.git(self.other, "checkout", "-q", "-B", "main", "origin/main")
        _ = self.git(self.other, "merge", "-q", "--no-ff", "--no-edit", f"origin/{_BRANCH}")
        _ = self.git(self.other, "push", "-q", "origin", "main")
        self.pulls.clear()

    def mergeable(self) -> str:
        trial = ["git", "merge-tree", "--write-tree", "main", _BRANCH]
        code = subprocess.run(
            trial, cwd=self.remote, env=self.env, capture_output=True, check=False
        ).returncode
        return "MERGEABLE" if code == 0 else "CONFLICTING"

    def gh(self, argv: Sequence[str]) -> str:
        if argv[1:3] == ["pr", "list"]:
            return json.dumps(
                [
                    {
                        "number": number,
                        "headRefOid": self.git(self.remote, "rev-parse", _BRANCH).strip(),
                        "mergeable": self.mergeable(),
                        "statusCheckRollup": self.checks,
                    }
                    for number in self.pulls
                ]
            )
        if argv[1:3] == ["pr", "create"]:
            self.pulls.append(1)
        else:
            assert argv[1:4] == ["pr", "merge", "1"], argv
            self.merge_pull()
        return ""

    def sync(self) -> str:
        real = vault_runner(self.vault, _env(self.tmp), python_dir=_PYTHON_DIR)

        def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
            if argv[0] != "gh":
                return real(argv)
            return subprocess.CompletedProcess(list(argv), 0, self.gh(list(argv)), "")

        return sync_memory(self.vault, machine=_MACHINE, run=run)

    def read(self, path: str) -> str:
        return (self.vault / path).read_text()


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        _ = (root / name).write_text(text)


@pytest.fixture
def world(tmp_path: Path) -> _World:
    return _World(tmp_path)


def test_nothing_changed_pushes_nothing(world: _World) -> None:
    assert world.sync() == "the vault matches origin/main"
    assert world.pulls == []
    assert world.git(world.remote, "branch", "--list", _BRANCH) == ""


def test_upstream_commits_reach_the_checkout(world: _World) -> None:
    _ = world.push_upstream({"memory/t/new.md": "from elsewhere\n"})

    assert world.sync() == "the vault matches origin/main"
    assert world.read("memory/t/new.md") == "from elsewhere\n"
    assert world.pulls == []


def test_local_notes_are_published_then_merged_and_stay_editable(world: _World) -> None:
    _write(world.vault, {"memory/t/mine.md": "v1\n", "memory/t/shared.md": "one\nlocal\n"})

    assert world.sync() == f"local notes pushed to {_BRANCH}"
    assert world.published(_BRANCH, "memory/t/mine.md") == "v1\n"
    assert world.pulls == [1]

    _write(world.vault, {"memory/t/mine.md": "v2\n"})
    world.checks = [{"name": "validate", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    assert world.sync() == f"local notes pushed to {_BRANCH}"
    assert world.published("main", "memory/t/mine.md") == "v1\n"
    assert world.published(_BRANCH, "memory/t/mine.md") == "v2\n"

    assert world.sync() == "the vault matches origin/main"
    assert world.published("main", "memory/t/mine.md") == "v2\n"
    assert world.read("memory/t/mine.md") == "v2\n"


def test_different_files_on_both_sides_merge(world: _World) -> None:
    _write(world.vault, {"memory/t/shared.md": "mine\n"})
    _ = world.push_upstream({"memory/t/other.md": "theirs\n"})

    _ = world.sync()

    assert world.read("memory/t/shared.md") == "mine\n"
    assert world.read("memory/t/other.md") == "theirs\n"
    assert world.published(_BRANCH, "memory/t/shared.md") == "mine\n"
    assert world.published(_BRANCH, "memory/t/other.md") == "theirs\n"


def test_a_conflict_keeps_the_local_note_and_fails_naming_it(world: _World) -> None:
    _write(world.vault, {"memory/t/shared.md": "mine\n"})
    _ = world.push_upstream({"memory/t/shared.md": "theirs\n"})

    for _ in range(2):
        with pytest.raises(MemorySyncError, match=r"local version kept: memory/t/shared\.md"):
            _ = world.sync()
        assert world.read("memory/t/shared.md") == "mine\n"
        assert world.git(world.vault, "status", "--porcelain") == ""

    assert world.published(_BRANCH, "memory/t/shared.md") == "mine\n"
    assert world.published("main", "memory/t/shared.md") == "theirs\n"


def test_failed_checks_fail_the_round_and_leave_the_pull_request(world: _World) -> None:
    _write(world.vault, {"memory/t/mine.md": "v1\n"})
    _ = world.sync()
    world.checks = [{"name": "validate", "status": "COMPLETED", "conclusion": "FAILURE"}]

    with pytest.raises(MemorySyncError, match="#1 has failed checks: validate"):
        _ = world.sync()
    assert world.pulls == [1]


def test_a_squashed_pull_request_leaves_the_checkout_on_main(world: _World) -> None:
    _write(world.vault, {"memory/t/mine.md": "v1\n"})
    _ = world.sync()
    _ = world.push_upstream({"memory/t/mine.md": "v1\n"})
    world.pulls.clear()

    assert world.sync() == "the vault matches origin/main"
    assert world.git(world.vault, "rev-parse", "HEAD") == world.git(
        world.remote, "rev-parse", "main"
    )


def test_a_rejected_push_fails_and_keeps_the_note(world: _World) -> None:
    hook = world.remote / "hooks" / "pre-receive"
    _ = hook.write_text("#!/bin/sh\necho remote says no >&2\nexit 1\n")
    hook.chmod(0o755)
    _write(world.vault, {"memory/t/mine.md": "v1\n"})

    with pytest.raises(MemorySyncError, match="remote says no"):
        _ = world.sync()
    assert world.read("memory/t/mine.md") == "v1\n"
    assert world.pulls == []


def test_an_unfinished_merge_is_not_committed(world: _World) -> None:
    head = world.git(world.vault, "rev-parse", "HEAD")
    _ = (world.vault / ".git" / "MERGE_HEAD").write_text(head)

    with pytest.raises(MemorySyncError, match="unfinished merge"):
        _ = world.sync()


def test_a_vault_without_a_remote_or_git_is_left_alone(world: _World, tmp_path: Path) -> None:
    _ = world.git(world.vault, "remote", "remove", "origin")
    _write(world.vault, {"memory/t/mine.md": "v1\n"})
    assert world.sync() == "the vault has no origin remote; nothing to sync"
    assert world.git(world.vault, "status", "--porcelain").strip() == "?? memory/t/mine.md"

    plain = tmp_path / "plain"
    plain.mkdir()
    outcome = sync_memory(
        plain, machine=_MACHINE, run=vault_runner(plain, _env(tmp_path), python_dir=_PYTHON_DIR)
    )
    assert outcome.endswith("is not a git checkout; nothing to sync")


def test_the_first_round_leaves_main_where_commits_are_refused(world: _World) -> None:
    _write(world.vault, {"memory/t/mine.md": "v1\n"})

    assert world.sync() == f"local notes pushed to {_BRANCH}"
    assert world.branch() == _BRANCH
    assert world.published(_BRANCH, "memory/t/mine.md") == "v1\n"


def test_an_existing_sync_branch_is_switched_to_and_kept(world: _World) -> None:
    _write(world.vault, {"memory/t/mine.md": "v1\n"})
    _ = world.sync()
    head = world.git(world.vault, "rev-parse", _BRANCH)
    _ = world.git(world.vault, "switch", "-q", "main")
    _write(world.vault, {"memory/t/later.md": "v2\n"})

    _ = world.sync()

    assert world.branch() == _BRANCH
    assert head.strip() in world.git(world.vault, "rev-list", "HEAD")


@pytest.mark.parametrize("switch", [("-c", "topic"), ("--detach",)])
def test_any_other_checkout_is_left_alone(world: _World, switch: tuple[str, ...]) -> None:
    _ = world.git(world.vault, "switch", "-q", *switch)
    _write(world.vault, {"memory/t/mine.md": "v1\n"})
    before = world.branch()

    with pytest.raises(MemorySyncError, match="left as it is"):
        _ = world.sync()
    assert world.branch() == before
    assert world.git(world.vault, "status", "--porcelain").strip() == "?? memory/t/mine.md"


def test_a_refused_commit_keeps_the_note_and_still_takes_upstream(world: _World) -> None:
    big = "x" * 9000
    _write(world.vault, {"memory/t/big.md": big, "memory/t/other.md": "mine\n"})
    world.push_upstream({"memory/t/new.md": "from elsewhere\n"})

    with pytest.raises(MemorySyncError, match=r"not committed: .*memory/t/big\.md is 9000 chars"):
        _ = world.sync()
    assert world.read("memory/t/big.md") == big
    assert world.read("memory/t/other.md") == "mine\n"
    assert world.read("memory/t/new.md") == "from elsewhere\n"
    assert world.git(world.vault, "diff", "--cached", "--name-only") == ""
    assert world.git(world.remote, "branch", "--list", _BRANCH) == ""

    world.push_upstream({"memory/t/other.md": "theirs\n"})
    with pytest.raises(MemorySyncError, match="cannot merge origin/main"):
        _ = world.sync()
    assert world.read("memory/t/other.md") == "mine\n"


def test_union_merged_indexes_take_both_appends(world: _World) -> None:
    world.push_upstream({".gitattributes": (_TEMPLATE / ".gitattributes").read_text()})
    _ = world.sync()
    here, there = "- [a](t/a.md) - here\n", "- [b](t/b.md) - there\n"
    _write(world.vault, {"memory/MEMORY.md": _INDEX + here, "memory/t/a.md": "a\n"})
    world.push_upstream({"memory/MEMORY.md": _INDEX + there, "memory/t/b.md": "b\n"})

    assert world.sync() == f"local notes pushed to {_BRANCH}"
    merged = world.published(_BRANCH, "memory/MEMORY.md")
    assert here in merged and there in merged
    assert world.read("memory/MEMORY.md") == merged


def test_checks_are_judged_by_conclusion_or_state() -> None:
    assert judge_checks([]) == CheckVerdict((), pending=False)
    assert judge_checks(
        [{"conclusion": "", "status": "IN_PROGRESS"}, {"context": "scan", "state": "ERROR"}]
    ) == CheckVerdict(("scan",), pending=True)
