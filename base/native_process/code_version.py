"""Code version: the integer that orders one commit of this repository against another.

The version is the number of first-parent commits reachable from a commit
(`git rev-list --count --first-parent <sha>`). On `main`, whose history is
linear through squash merges, every merge raises it by exactly one, so a larger
number is always newer code. It needs no release process and no bump
discipline, and it orders commits inside one day.

It fails fast. A tree that is not a git checkout (a wheel, a tarball) has no
version, and a missing version is not `0`. A shallow clone counts only the
commits it holds, which under-reports.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

_GIT_TIMEOUT_S = 10


class CodeVersionError(RuntimeError):
    """A code version cannot be determined."""


def first_parent_count(
    repo: Path,
    rev: str = "HEAD",
    *,
    run_git: Callable[[Path, list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> int:
    """The number of first-parent commits reachable from `rev` in `repo`.

    Raises:
        CodeVersionError: `repo` is not a git checkout, `rev` does not resolve,
            git is missing, or git does not answer in time.
    """
    argv = ["git", "rev-list", "--count", "--first-parent", rev]
    try:
        result = (_run_git if run_git is None else run_git)(repo, argv)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CodeVersionError(f"`{' '.join(argv)}` did not run in {repo}: {exc}") from exc
    if result.returncode != 0:
        raise CodeVersionError(
            f"`{' '.join(argv)}` failed in {repo} (exit {result.returncode}): "
            f"{result.stderr.strip() or 'no output'}"
        )
    try:
        return int(result.stdout.strip())
    except ValueError as exc:
        raise CodeVersionError(
            f"`{' '.join(argv)}` in {repo} did not print a commit count: {result.stdout!r}"
        ) from exc


def _run_git(repo: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — git + fixed flags; `rev` is a captured sha
        argv,
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=_GIT_TIMEOUT_S,
    )
