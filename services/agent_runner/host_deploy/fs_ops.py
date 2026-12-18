from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

from base.db.sqlite.write import backup_to, read_transaction

from .contracts import PruneResult


def read_symlink_target(link: Path) -> Path | None:
    if not link.is_symlink() and not link.exists():
        return None
    return link.resolve()


def write_bytes_atomic(path: Path, data: bytes, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
    ) as stream:
        tmp = Path(stream.name)
        try:
            _ = stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode & 0o777)
            os.fsync(stream.fileno())
            _ = tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def sqlite_backup(source: Path, destination: Path, *, darwin: bool = False) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with read_transaction(source, timeout_s=5.0) as src_conn:
        backup_to(src_conn, destination, darwin=darwin, timeout_s=5.0)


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
    protected = _protected_release_names(resolved_dir, current_link, previous_link)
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
