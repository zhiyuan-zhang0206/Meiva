# meiva:note
# Local binary artifact operations for harness CLI updates: atomic symlink replacement,
# backup copies, JSONL install-log persistence, open-file inspection via lsof, and
# retained Claude version pruning.
# meiva:link base/lm/harness/docs/cli-convergence.md

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from meiva_meta_harness.host.env.harness.catalog import (
    HarnessSpec,
    OutcomeStatus,
    UpdateSource,
    version_key,
)
from meiva_meta_harness.host.env.harness.policy import (
    VERSION_FILENAME_PATTERN,
    InUseInspector,
    redact_secrets,
)


def default_in_use_paths(versions_dir: Path, *, path_env: str | None) -> set[Path] | None:
    """Return resolved paths under versions_dir held open by any process, or None if unavailable."""
    lsof = shutil.which("lsof", path=path_env)
    if lsof is None:
        return None
    try:
        proc = subprocess.run(  # noqa: S603 — fixed lsof argv inspecting version binaries
            [lsof, "-Fn", "+D", str(versions_dir)],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # lsof exits 1 with empty output when no process holds a file open; any stderr or other
    # exit status means inspection was incomplete, so callers must skip pruning.
    if proc.returncode == 0:
        found: set[Path] = set()
        for line in proc.stdout.splitlines():
            if line.startswith("n"):
                found.add(Path(line[1:]).resolve())
        return found
    if proc.returncode == 1 and not proc.stdout.strip() and not proc.stderr.strip():
        return set()
    return None


def atomic_symlink_replace(link_path: Path, target: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=link_path.parent, prefix=f".{link_path.name}.rollback-")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.unlink()
        tmp_path.symlink_to(target)
        _ = tmp_path.replace(link_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def create_same_dir_backup(found_path: Path) -> Path | None:
    """Copy a regular file to a sibling temp path so rollback via replace() is atomic."""
    if not (found_path.is_file() and not found_path.is_symlink()):
        return None
    fd, tmp_name = tempfile.mkstemp(dir=found_path.parent, prefix=f".{found_path.name}.backup-")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        _ = shutil.copy2(found_path, tmp_path)
        return tmp_path
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def append_install_log(
    log_file: Path,
    *,
    now: datetime,
    harness: HarnessSpec,
    status: OutcomeStatus,
    previous_version: str,
    installed_version: str,
    method: str,
    source: UpdateSource,
    previous_target: str = "",
    flags_ok: bool | None = None,
    rolled_back: bool = False,
    detail: str = "",
) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {
        "at": now.isoformat(timespec="seconds"),
        "harness": harness.cli,
        "status": status,
        "previous": previous_version,
        "installed": installed_version,
        "previous_target": previous_target,
        "flags_ok": flags_ok,
        "rolled_back": rolled_back,
        "method": method,
        "source": source,
        "detail": redact_secrets(detail),
    }
    with log_file.open("a", encoding="utf-8") as f:
        _ = f.write(json.dumps(record) + "\n")


def backup_binary(
    found_path: Path, backup_dir: Path, cli: str, current_version: str
) -> Path | None:
    if not (found_path.is_file() and not found_path.is_symlink()):
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"{cli}-{current_version or 'unknown'}.bak"
    _ = shutil.copy2(found_path, backup_path)
    return backup_path


def prune_claude_versions(
    versions_dir: Path,
    *,
    retain_count: int,
    protected_paths: frozenset[Path],
    inspect_in_use: InUseInspector,
) -> tuple[Path, ...]:
    if not versions_dir.is_dir():
        return ()
    candidates = [
        entry
        for entry in versions_dir.iterdir()
        if entry.is_file()
        and not entry.is_symlink()
        and VERSION_FILENAME_PATTERN.fullmatch(entry.name) is not None
    ]
    if len(candidates) <= retain_count:
        return ()
    in_use = inspect_in_use(versions_dir)
    if in_use is None:
        return ()
    ranked = sorted(candidates, key=lambda p: version_key(p.name), reverse=True)
    keep: set[Path] = {p.resolve() for p in ranked[:retain_count]}
    keep.update(p.resolve() for p in protected_paths)
    keep.update(p.resolve() for p in in_use)
    removed: list[Path] = []
    for candidate in ranked:
        if candidate.resolve() in keep:
            continue
        candidate.unlink(missing_ok=True)
        removed.append(candidate)
    return tuple(removed)


def claude_versions_dir(binary_path: Path, user_home: Path) -> Path:
    resolved = binary_path.resolve()
    if resolved.parent.name == "versions" and resolved.parent.parent.name == "claude":
        return resolved.parent
    return user_home / ".local" / "share" / "claude" / "versions"
