from __future__ import annotations

import contextlib
import datetime
import subprocess
from dataclasses import dataclass
from pathlib import Path

from base.api_contracts.machine_identity import MachineIdentityReader
from base.host.boundary.process import stderr_text, stdout_text
from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import ProcessKind
from meiva_meta_harness.host.git.gitenv import git_env

_DEFAULT_GITIGNORE = """\
# Meiva memory pool — markdown notes only; swap / cache files do not enter history.
.DS_Store
*.swp
*.swo
*~
.cache/
"""


class MemoryRemoteMissing(RuntimeError):  # noqa: N818
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    pass


class MemoryRepoUninitialized(RuntimeError):  # noqa: N818
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    pass


class MemoryBranchMismatch(RuntimeError):  # noqa: N818
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    pass


def memory_remote(raw: str) -> str:
    env = raw.strip()
    if env:
        return env
    raise MemoryRemoteMissing(
        "memory remote not set: run `meiva memory init --remote <git-url>` to create a "
        "remote-backed pool, or `meiva memory init --keep-local` for a pool that stays on this machine."
    )


def branch_name(*, machine: MachineIdentityReader) -> str:
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    if "agent-runner" in machine.role():
        return f"machine-{machine.name()}"
    return "main"


# meiva:note
# The branch a remote-backed checkout stays on: `main` plus this machine's notes not merged yet.
# The `memory-sync` schedule moves a checkout on `main` to it and publishes it.
# meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
def sync_branch(machine_name: str) -> str:
    return f"sync/{machine_name}"


def pull_main(*, root: Path, keep_local: bool, branch: str) -> str:
    # meiva:note
    # pull_main fast-forwards the supplied root from origin/<branch> and returns its HEAD. keep_local only reads HEAD, including when no remote or requested branch exists. Divergence fails without discarding local commits.
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    if keep_local:
        return run_git("rev-parse", "HEAD", cwd=root)
    run_git("fetch", "origin", branch, cwd=root)
    run_git("merge", "--ff-only", f"origin/{branch}", cwd=root)
    return run_git("rev-parse", "HEAD", cwd=root)


def is_initialized(*, root: Path) -> bool:
    return (root / ".git").is_dir()


GIT_TIMEOUT_S = 120.0


def run_git(*args: str, cwd: Path, timeout: float = GIT_TIMEOUT_S) -> str:
    # meiva:note
    # run_git passes the per-command timeout to run_bounded, raises CalledProcessError for nonzero exits, and propagates TimeoutExpired. It returns stripped stdout only on success.
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    return _git(args, cwd=cwd, timeout=timeout)


def _git(args: tuple[str, ...], *, cwd: Path, timeout: float) -> str:
    argv = ["git", *args]
    kind = ProcessKind.TOOL
    result = run_bounded(
        kind,
        argv,
        timeout,
        env=git_env(child_environment(kind)),
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, argv, output=stdout_text(result), stderr=stderr_text(result)
        )
    return stdout_text(result).strip()


def init_local_repo(branch: str, cwd: Path) -> None:
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    cwd.parent.mkdir(parents=True, exist_ok=True)
    run_git("init", "-q", "-b", branch, str(cwd), cwd=cwd.parent)
    run_git("config", "user.email", "meiva@local", cwd=cwd)
    run_git("config", "user.name", "Meiva Local", cwd=cwd)
    gitignore = cwd / ".gitignore"
    gitignore.write_text(_DEFAULT_GITIGNORE)
    run_git("add", ".gitignore", cwd=cwd)
    run_git("commit", "-q", "-m", f"init: local memory on {branch}", cwd=cwd)


def _strip_remotes(cwd: Path) -> None:
    for name in run_git("remote", cwd=cwd).split():
        run_git("remote", "remove", name, cwd=cwd)


@dataclass(frozen=True)
class RepoStatus:
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    branch: str
    is_clean: bool
    local_commits_on_branch: int
    ahead_of_main: int
    behind_main: int
    last_fetch: str


def reconcile_initialized(*, root: Path, branch: str, synced: str, keep_local: bool) -> None:
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    current = run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=root)
    if current not in (branch, synced):
        raise MemoryBranchMismatch(
            f"{root} is already a git repo but on branch {current!r}, expected {branch!r}. "
            f"Manually switch: `git -C {root} checkout {branch}` "
            "(confirm working tree has no unpushed in-flight work)."
        )
    if keep_local:
        _strip_remotes(root)


def init(*, root: Path, branch: str, remote: str) -> None:
    # meiva:note
    # Clone the selected remote into the selected checkout, select or publish the requested branch, and seed the shared gitignore only when missing. The plugin's scaffold decides whether a checkout needs initialization before calling this operation.
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    run_git("clone", remote, str(root), cwd=root.parent)

    remote_branches = run_git("ls-remote", "--heads", "origin", branch, cwd=root)
    if remote_branches:
        run_git("checkout", branch, cwd=root)
    else:
        run_git("checkout", "-b", branch, cwd=root)
        run_git("push", "-u", "origin", branch, cwd=root)

    gitignore = root / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(_DEFAULT_GITIGNORE)
        run_git("add", ".gitignore", cwd=root)
        run_git("commit", "-m", f"init: .gitignore on {branch}", cwd=root)
        run_git("push", cwd=root)


def status(*, root: Path, track_branch: str, zone: datetime.tzinfo) -> RepoStatus:
    # meiva:link meiva_meta_harness/operations/toolchain/git/docs/memory-repo.md
    if not is_initialized(root=root):
        raise MemoryRepoUninitialized(
            f"{root} is not yet a git repo — run `meiva memory init` first."
        )

    branch = run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=root)
    is_clean = run_git("status", "--porcelain", cwd=root) == ""
    local_commits = int(run_git("rev-list", "--count", "HEAD", cwd=root))

    ahead = behind = 0
    with contextlib.suppress(subprocess.CalledProcessError):
        counts = run_git(
            "rev-list", "--left-right", "--count", f"HEAD...origin/{track_branch}", cwd=root
        )
        ahead_s, behind_s = counts.split()
        ahead, behind = int(ahead_s), int(behind_s)

    fetch_head = root / ".git" / "FETCH_HEAD"
    if fetch_head.exists():
        last_fetch = (
            datetime.datetime.fromtimestamp(
                fetch_head.stat().st_mtime,
                tz=datetime.UTC,
            )
            .astimezone(zone)
            .isoformat(timespec="seconds")
        )
    else:
        last_fetch = "never"

    return RepoStatus(
        branch=branch,
        is_clean=is_clean,
        local_commits_on_branch=local_commits,
        ahead_of_main=ahead,
        behind_main=behind,
        last_fetch=last_fetch,
    )
