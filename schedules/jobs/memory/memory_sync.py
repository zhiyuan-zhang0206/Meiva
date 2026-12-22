# meiva:note
# One round of the shared-memory sync for the Vault checkout, which stays on this machine's
# `sync/<machine>` branch: `origin/main` plus the notes not merged yet. Commit the notes agents
# wrote, merge the previous round's pull request when its checks are green, merge `origin/main`
# into the branch, and push what `main` still lacks.
#
# Git does the merging and every hook runs. A commit the pool's hook refuses leaves the files
# uncommitted and the round still takes `main` in (git refuses to overwrite them), a conflicting
# merge is aborted, and no push is forced, so a failed round leaves the notes as they were. There
# is no retry: a failed round reports why and the next slot starts over.
#
# Sync pull requests are merged with a merge commit, so the pushed commits stay ancestors of
# `main` and a note edited again afterwards merges cleanly.
# meiva:link schedules/README.md

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field, TypeAdapter

from base.host.env.lifecycle import run_bounded
from base.host.env.process_lifecycle import ProcessKind
from meiva_meta_harness.operations.toolchain.git.memory_repo import sync_branch
from schedules.plans.memory.pr_checks import judge_checks

# The note folders of the Vault; anything else in the checkout is not synced.
_NOTE_DIRS = ("memory", "sources", "papers")
_COMMAND_TIMEOUT_S = 120.0
# How much of a refusing hook's output the run record keeps.
_REASON_CHARS = 1000
# GitHub over HTTPS with the `gh` login. The empty helper drops inherited ones: a stale keychain
# entry answers first and gets 401. The rewrites send an SSH origin the same way.
_GITHUB = (
    "-c",
    "credential.helper=",
    "-c",
    "credential.helper=!gh auth git-credential",
    "-c",
    "url.https://github.com/.insteadOf=git@github.com:",
    "-c",
    "url.https://github.com/.insteadOf=ssh://git@github.com/",
)


class MemorySyncError(RuntimeError):
    pass


class _Pull(BaseModel):
    number: int
    head: str = Field(alias="headRefOid")
    mergeable: Literal["MERGEABLE", "CONFLICTING", "UNKNOWN"]
    checks: list[dict[str, object]] = Field(alias="statusCheckRollup")


_PULLS = TypeAdapter(list[_Pull])


class Runner(Protocol):
    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]: ...


# `python_dir` leads PATH: the pool's hooks call `python3` and need this interpreter's packages,
# not the system one.
def vault_runner(vault: Path, env: Mapping[str, str], *, python_dir: Path) -> Runner:
    author = {"NAME": "Meiva memory sync", "EMAIL": "memory-sync@meiva.invalid"}
    path = os.pathsep.join((str(python_dir), env["PATH"]))
    environment = {**env, "PATH": path, "GIT_TERMINAL_PROMPT": "0"} | {
        f"GIT_{role}_{key}": value
        for role in ("AUTHOR", "COMMITTER")
        for key, value in author.items()
    }

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return run_bounded(
            ProcessKind.SCHEDULE_JOB,
            list(argv),
            _COMMAND_TIMEOUT_S,
            capture_output=True,
            text=True,
            env=environment,
            cwd=vault,
        )

    return run


def _checked(run: Runner, *argv: str) -> str:
    result = run(argv)
    if result.returncode != 0:
        command = " ".join(arg for arg in argv if arg != "-c" and arg not in _GITHUB)
        raise MemorySyncError(f"`{command}` failed: {result.stderr.strip()}")
    return result.stdout.strip()


# The first round moves a checkout on `main` to this machine's branch, carrying uncommitted
# files. An existing branch is switched to as it is; any other checkout is left alone.
def _switch_to(run: Runner, branch: str) -> None:
    current = run(("git", "symbolic-ref", "-q", "--short", "HEAD")).stdout.strip()
    if current == branch:
        return
    if current != "main":
        where = current or "a detached HEAD"
        raise MemorySyncError(f"the checkout is on {where}, not main or {branch}; left as it is")
    exists = run(("git", "rev-parse", "-q", "--verify", f"refs/heads/{branch}")).returncode == 0
    _ = _checked(run, "git", "switch", "-q", *(() if exists else ("-c",)), branch)


# Returns why the notes could not be committed, with nothing left staged; "" on success.
def _commit_notes(run: Runner, vault: Path, machine: str) -> str:
    if folders := [name for name in _NOTE_DIRS if (vault / name).is_dir()]:
        _ = _checked(run, "git", "add", "-A", "--", *folders)
    if run(("git", "diff", "--cached", "--quiet")).returncode == 0:
        return ""
    commit = run(("git", "commit", "-q", "-m", f"memory: sync notes from {machine}"))
    if commit.returncode == 0:
        return ""
    _ = _checked(run, "git", "reset", "-q")
    reason = " ".join(f"{commit.stderr} {commit.stdout}".split())
    return f"local notes were not committed: {reason[:_REASON_CHARS]}"


def _fetch_main(run: Runner) -> None:
    refspec = "+refs/heads/main:refs/remotes/origin/main"
    _ = _checked(run, "git", *_GITHUB, "fetch", "-q", "origin", refspec)


# Returns whether a pull request is still open for the branch, and why it cannot merge, if so.
def _merge_open_pr(run: Runner, branch: str) -> tuple[bool, str]:
    fields = "number,headRefOid,mergeable,statusCheckRollup"
    listing = _checked(
        run, "gh", "pr", "list", "--head", branch, "--base", "main", "--json", fields
    )
    pulls = _PULLS.validate_json(listing)
    if not pulls:
        return False, ""
    pull = pulls[0]
    number = str(pull.number)
    verdict = judge_checks(pull.checks)
    if verdict.failed:
        return True, f"pull request #{number} has failed checks: {', '.join(verdict.failed)}"
    if verdict.pending or pull.mergeable == "CONFLICTING":
        return True, ""
    _ = _checked(run, "gh", "pr", "merge", number, "--merge", "--match-head-commit", pull.head)
    _fetch_main(run)
    return False, ""


# Returns why `origin/main` could not be merged, leaving the checkout as it was; "" on success.
def _merge_main(run: Runner) -> str:
    merge = run(("git", "merge", "-q", "--ff", "--no-edit", "origin/main"))
    if merge.returncode == 0:
        return ""
    conflicts = _checked(run, "git", "diff", "--name-only", "--diff-filter=U").splitlines()
    if run(("git", "rev-parse", "-q", "--verify", "MERGE_HEAD")).returncode == 0:
        _ = _checked(run, "git", "merge", "--abort")
    if conflicts:
        return f"conflict with origin/main, local version kept: {', '.join(conflicts)}"
    return f"cannot merge origin/main: {' '.join(merge.stderr.split())}"


def _publish(run: Runner, *, branch: str, machine: str, has_pr: bool) -> None:
    _ = _checked(run, "git", *_GITHUB, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    if has_pr:
        return
    title = f"memory: sync notes from {machine}"
    body = "Opened by the `memory-sync` schedule. Merge with a merge commit, not a squash."
    _ = _checked(
        run, "gh", "pr", "create", "--head", branch, "--base", "main", "--title", title,
        "--body", body,
    )  # fmt: skip


def sync_memory(vault: Path, *, machine: str, run: Runner) -> str:
    """Run one sync round on `vault`; return what happened, or raise `MemorySyncError`."""
    if not (vault / ".git").exists():
        return f"{vault} is not a git checkout; nothing to sync"
    if "origin" not in _checked(run, "git", "remote").split():
        return "the vault has no origin remote; nothing to sync"
    # Committing a stopped merge would publish conflict markers.
    if run(("git", "rev-parse", "-q", "--verify", "MERGE_HEAD")).returncode == 0:
        raise MemorySyncError(f"{vault} has an unfinished merge; finish or abort it")
    branch = sync_branch(machine)
    _switch_to(run, branch)
    refused = _commit_notes(run, vault, machine)
    _fetch_main(run)
    has_pr, checks_problem = _merge_open_pr(run, branch)
    conflict = _merge_main(run)
    main_tree = _checked(run, "git", "rev-parse", "origin/main^{tree}")
    if _checked(run, "git", "rev-parse", "HEAD^{tree}") == main_tree:
        # Same content as main under other commits (a squashed pull request): adopt main.
        _ = _checked(run, "git", "reset", "-q", "--keep", "origin/main")
    ahead = _checked(run, "git", "rev-list", "--count", "origin/main..HEAD") != "0"
    if ahead:
        # A conflicting branch is pushed too, so it can be resolved on the pull request.
        _publish(run, branch=branch, machine=machine, has_pr=has_pr)
    if problem := "; ".join(filter(None, (refused, conflict, checks_problem))):
        raise MemorySyncError(problem)
    return f"local notes pushed to {branch}" if ahead else "the vault matches origin/main"
