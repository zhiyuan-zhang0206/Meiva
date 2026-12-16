from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx

from base.db.sqlite.write import backup_to, read_transaction
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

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


def sqlite_backup(source: Path, destination: Path, *, darwin: bool = False) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with read_transaction(source, timeout_s=5.0) as src_conn:
        backup_to(src_conn, destination, darwin=darwin, timeout_s=5.0)


# Keys a later status write keeps from the earlier document unless it supplies its own: the
# timing record and prepare-time cache flags must survive each leg's terminal status overwrite.
CARRIED_STATUS_KEYS: tuple[str, ...] = (
    "stages",
    "timings",
    "prune",
    "cache_hits",
    "skipped_components",
    "web_unchanged",
)


def write_deploy_status(
    status_path: Path,
    result: DeployResult,
    *,
    now: datetime,
    extra: Mapping[str, object] | None = None,
) -> None:
    payload: dict[str, object] = {
        "release_id": result.release_id,
        "status": result.status,
        "current_target": result.current_target,
        "previous_target": result.previous_target,
        "backup_dir": result.backup_dir,
        "message": result.message,
        "updated_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
    prior = read_deploy_status(status_path)
    if prior is not None:
        for key in CARRIED_STATUS_KEYS:
            if key in prior:
                payload[key] = prior[key]
    if extra:
        payload.update(extra)
    write_text_atomic(status_path, json.dumps(payload, indent=2) + "\n")


def read_deploy_status(status_path: Path) -> dict[str, object] | None:
    if not status_path.is_file():
        return None
    try:
        parsed = object_of(json.loads, status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if is_object_dict(parsed) else None


def default_run_subprocess(
    args: Sequence[str],
    env: dict[str, str] | None = None,
    *,
    cwd: Path | None = None,
) -> tuple[int, str]:
    completed = subprocess.run(  # noqa: S603 - explicit deployer binary args
        list(args),
        env=env,
        cwd=None if cwd is None else str(cwd),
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


def default_health_probe(url: str, timeout_s: float = 2.0) -> tuple[bool, str | None]:
    try:
        response = httpx.get(url, timeout=timeout_s, trust_env=False)
    except httpx.HTTPError:
        return False, None
    if not (200 <= response.status_code < 300):
        return False, None
    try:
        parsed = object_of(json.loads, response.content)
    except ValueError:
        return True, None
    if is_object_dict(parsed):
        sha = parsed.get("sha")
        if isinstance(sha, str) and sha:
            return True, sha
    return True, None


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


def default_disk_free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return int(shutil.disk_usage(probe).free)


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


def prune_backups(
    backups_dir: Path,
    *,
    keep: int = 2,
    protected_names: set[str] | None = None,
) -> tuple[str, ...]:
    if keep < 1 or not backups_dir.is_dir():
        return ()
    entries = _collect_release_entries(backups_dir.resolve(), "")
    _kept, removed = select_releases_to_prune(
        entries, protected_names=protected_names or set(), keep=keep
    )
    _remove_release_entries(backups_dir.resolve(), removed)
    return removed


def _validate_tar_link(member: tarfile.TarInfo, target: Path, resolved_root: Path) -> None:
    link = member.linkname
    if not link or link.startswith("/") or "\x00" in link:
        raise ValueError(f"Unsafe tar link target in {member.name!r}: {link!r}")
    base = resolved_root if member.islnk() else target.parent
    resolved_link = (base / link).resolve()
    if not resolved_link.is_relative_to(resolved_root):
        raise ValueError(f"Tar link escapes destination in {member.name!r}: {link!r}")


def _validate_tar_member(member: tarfile.TarInfo, root: Path) -> None:
    raw_name = member.name
    if not raw_name or raw_name.startswith("/") or "\\" in raw_name or "\x00" in raw_name:
        raise ValueError(f"Unsafe tar member path: {raw_name!r}")
    if ".." in Path(raw_name).parts:
        raise ValueError(f"Tar member escapes destination: {raw_name!r}")
    if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
        raise ValueError(f"Unsupported special file in tar archive: {raw_name!r}")
    resolved_root = root.resolve()
    target = (resolved_root / raw_name).resolve()
    if not target.is_relative_to(resolved_root):
        raise ValueError(f"Tar member resolves outside root: {raw_name!r}")
    if member.issym() or member.islnk():
        _validate_tar_link(member, target, resolved_root)


def safe_extract_tar_gz(tar_path: Path, dest_dir: Path) -> None:
    """Validate every tar member and safely extract a .tar.gz archive using filter='data'."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()
    with tarfile.open(tar_path, mode="r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            _validate_tar_member(member, resolved_dest)
        tf.extractall(resolved_dest, members=members, filter="data")
