"""Host version — derived from the checkout's commit, never hand-maintained.

The host version is the date axis of the running build: `YYYY.M.D` from the
commit date of the checkout's HEAD, with `+g<short-sha>` added in the display
form. It always exists on every checkout-mode machine, advances by itself,
and needs no release process and no bump discipline (an earlier task design §5.5
v3 — the hand-maintained `[project].version` was rejected as the gate source;
it survives only as the checkout-less fallback).

The gates compare against the bare `YYYY.M.D` string. Prefer the display form only where a human reads it (status output,
log lines).

Fallback chain: git-derived date -> `[project].version` from `pyproject.toml`
(the checkout-less / wheel case) -> `HostVersionError` (callers surface
"unknown" rather than guessing a number a gate would trust).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from subprocess import SubprocessError

from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import ProcessKind
from meiva_meta_harness.host.git.gitenv import git_env
from meiva_meta_harness.host.git.host_version_plan import (
    PyprojectVersionError,
    derived_from_log,
    display_form,
    unreadable_pyproject_message,
    version_from_pyproject,
)

_GIT_TIMEOUT_S = 10.0


# meiva:note
# Repository root derived from this module's path (`meiva_meta_harness/host/git/host_version.py`).
def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


class HostVersionError(RuntimeError):
    """No host version could be derived — not a git checkout and no usable
    `pyproject.toml` version. Callers must not substitute a default."""


def host_version_from_repo(repo: Path) -> str:
    """The Meiva version this checkout carries (`[project].version` in its
    pyproject.toml) — the host version `engines.meiva` is checked against."""
    pyproject = repo / "pyproject.toml"
    try:
        raw = pyproject.read_text(encoding="utf-8")
    except OSError as e:
        raise HostVersionError(unreadable_pyproject_message(str(repo))) from e
    try:
        return version_from_pyproject(raw, str(pyproject))
    except PyprojectVersionError as e:
        raise HostVersionError(str(e)) from e


def _derived(repo: Path, environ: Mapping[str, str]) -> tuple[str, str] | None:
    """(bare version, short sha) from `repo`'s HEAD commit, or None."""
    try:
        result = run_bounded(
            ProcessKind.TOOL,
            ["git", "-C", str(repo), "log", "-1", "--format=%cd|%h", "--date=short"],
            _GIT_TIMEOUT_S,
            capture_output=True,
            text=True,
            env=git_env(child_environment(ProcessKind.TOOL, environ=environ)),
        )
    except (OSError, SubprocessError):
        return None
    return derived_from_log(result.returncode, result.stdout)


# meiva:note
# `environ` is the environment the `git log` subprocess runs under, named by the caller (a `Host`,
# a host launch environment, a turn context's `require_environ()`); deriving a version is not a reason to read
# the live process environment.
def host_version(repo: Path | None = None, *, environ: Mapping[str, str]) -> str:
    """The gate-comparable host version: bare `YYYY.M.D`.

    Raises:
        HostVersionError: no git commit and no readable pyproject version.
    """
    repo = repo or _repo_root()
    derived = _derived(repo, environ)
    if derived is not None:
        return derived[0]
    return host_version_from_repo(repo)


def host_version_display(repo: Path | None = None, *, environ: Mapping[str, str]) -> str:
    """The human-facing form: `YYYY.M.D+g<short-sha>` when the checkout is a
    git repo, bare otherwise (falls back through `host_version`)."""
    repo = repo or _repo_root()
    derived = _derived(repo, environ)
    if derived is not None:
        return display_form(derived)
    return host_version(repo, environ=environ)
