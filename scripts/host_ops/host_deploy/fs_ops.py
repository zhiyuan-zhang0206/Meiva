from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .contracts import DeployResult, PruneResult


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


def write_text_atomic(path: Path, text: str, *, mode: int = 0o644) -> None:
    write_bytes_atomic(path, text.encode("utf-8"), mode=mode)


def copy_file_atomic(src: Path, dst: Path, *, mode: int | None = None) -> None:
    resolved_mode = (src.stat().st_mode & 0o777) if mode is None else mode
    write_bytes_atomic(dst, src.read_bytes(), mode=resolved_mode)


def sqlite_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    src_uri = f"file:{source}?mode=ro"
    with (
        sqlite3.connect(src_uri, uri=True, timeout=5.0) as src_conn,
        sqlite3.connect(str(destination), timeout=5.0) as dst_conn,
    ):
        src_conn.backup(dst_conn)


def write_deploy_status(status_path: Path, result: DeployResult, *, now: datetime) -> None:
    payload = {
        "release_id": result.release_id,
        "status": result.status,
        "current_target": result.current_target,
        "previous_target": result.previous_target,
        "backup_dir": result.backup_dir,
        "message": result.message,
        "updated_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
    write_text_atomic(status_path, json.dumps(payload, indent=2) + "\n")


def default_run_subprocess(
    args: Sequence[str], env: dict[str, str] | None = None
) -> tuple[int, str]:
    completed = subprocess.run(  # noqa: S603 - explicit deployer binary args
        list(args),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode, output


def default_probe_url(url: str, timeout_s: float = 2.0) -> bool:
    try:
        response = httpx.get(url, timeout=timeout_s, trust_env=False)
    except httpx.HTTPError:
        return False
    return 200 <= response.status_code < 300


def default_spawn_detached(args: Sequence[str], log_path: Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log_file:
        proc = subprocess.Popen(  # noqa: S603 - explicit self-invocation CLI args
            list(args),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return int(proc.pid)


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
