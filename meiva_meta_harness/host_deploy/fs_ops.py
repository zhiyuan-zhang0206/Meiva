from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Collection, Sequence
from pathlib import Path

from base.host import atomic_io
from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import DeployOperation, ProcessKind, deploy_timeout_s
from meiva_meta_harness.host.git.gitenv import git_env

from .contracts import PruneResult


def atomic_symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=link.parent, prefix=f".{link.name}.") as scratch:
        tmp = Path(scratch) / link.name
        tmp.symlink_to(target)
        _ = tmp.replace(link)


def read_symlink_target(link: Path) -> Path | None:
    if not link.is_symlink() and not link.exists():
        return None
    return link.resolve()


def write_bytes_atomic(path: Path, data: bytes, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_io.write_bytes_atomic(path, data, mode=mode)


def elapsed_seconds(start: float, end: float) -> float:
    """Return non-negative elapsed seconds rounded to millisecond precision."""
    return round(max(0.0, end - start), 3)


def default_run_subprocess(
    args: Sequence[str],
    env: dict[str, str] | None = None,
    *,
    cwd: Path | None = None,
    operation: DeployOperation = DeployOperation.PREFLIGHT,
) -> tuple[int, str]:
    kind = ProcessKind.DEPLOY_CHILD
    timeout = deploy_timeout_s(operation)
    environment = child_environment(kind) if env is None else env
    if operation is DeployOperation.GIT:
        environment = git_env(environment)
    try:
        completed = run_bounded(
            kind,
            args,
            timeout,
            env=environment,
            cwd=cwd,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        output = "".join(
            value if isinstance(value, str) else value.decode(errors="replace")
            for value in (exc.stdout, exc.stderr)
            if value is not None
        )
        return 124, f"{output}\n{args[0]} timed out after {timeout:g}s"

    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode, output


def select_releases_to_prune(
    entries: Sequence[tuple[str, int]],
    *,
    protected_names: set[str],
    keep: int,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if keep < 1:
        raise ValueError(f"keep must be >= 1, got {keep}")
    ranked = sorted(entries, key=lambda item: (item[1], item[0]), reverse=True)
    keep_set = {name for name, _mtime in ranked[:keep]} | protected_names
    kept = tuple(name for name, _mtime in ranked if name in keep_set)
    removed = tuple(name for name, _mtime in ranked if name not in keep_set)
    return kept, removed


def _protected_release_names(
    resolved_dir: Path, current_link: Path, previous_link: Path
) -> set[str]:
    protected: set[str] = set()
    for link in (current_link, previous_link):
        target = read_symlink_target(link)
        if target is not None and target.parent == resolved_dir:
            protected.add(target.name)
    return protected


def _collect_release_entries(resolved_dir: Path, prefix: str) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    for child in sorted(resolved_dir.iterdir()):
        if child.name.startswith("."):
            continue
        if prefix and not child.name.startswith(prefix):
            continue
        if child.is_dir() or child.is_symlink():
            entries.append((child.name, child.lstat().st_mtime_ns))
    return entries


def _remove_release_entries(resolved_dir: Path, removed: Sequence[str]) -> None:
    for name in removed:
        candidate = resolved_dir / name
        if candidate.is_symlink():
            candidate.unlink()
        else:
            shutil.rmtree(candidate)


def prune_releases(
    releases_dir: Path,
    *,
    current_link: Path,
    previous_link: Path,
    keep: int = 5,
    prefix: str = "",
    dry_run: bool = False,
    extra_protected: Collection[str] = (),
) -> PruneResult:
    if keep < 1:
        raise ValueError(f"keep must be >= 1, got {keep}")
    resolved_dir = releases_dir.resolve()
    if not resolved_dir.is_dir():
        return PruneResult(
            releases_dir=str(resolved_dir),
            kept=(),
            removed=(),
            protected=(),
            dry_run=dry_run,
        )
    protected = _protected_release_names(resolved_dir, current_link, previous_link) | set(
        extra_protected
    )
    entries = _collect_release_entries(resolved_dir, prefix)
    kept, removed = select_releases_to_prune(entries, protected_names=protected, keep=keep)
    if not dry_run:
        _remove_release_entries(resolved_dir, removed)
    return PruneResult(
        releases_dir=str(resolved_dir),
        kept=kept,
        removed=removed,
        protected=tuple(sorted(protected)),
        dry_run=dry_run,
    )
