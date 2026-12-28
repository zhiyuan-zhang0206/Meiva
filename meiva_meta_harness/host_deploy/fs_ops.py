from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import ValidationError

from base.api_contracts.host.health import HostHealth
from base.host import atomic_io
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import DeployOperation, ProcessKind, deploy_timeout_s
from meiva_meta_harness.host.git.gitenv import git_env

from .contracts import DeployResult, HostLayout, LastStopRecord, PruneResult

_log = logging.getLogger(__name__)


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


def write_text_atomic(path: Path, text: str, *, mode: int = 0o644) -> None:
    write_bytes_atomic(path, text.encode("utf-8"), mode=mode)


def elapsed_seconds(start: float, end: float) -> float:
    """Return non-negative elapsed seconds rounded to millisecond precision."""
    return round(max(0.0, end - start), 3)


def format_utc_iso(dt: datetime) -> str:
    """Format a datetime as UTC ISO-8601 with a trailing `Z`."""
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_utc_iso(raw: object) -> datetime | None:
    """Parse a timezone-aware ISO-8601 string into UTC, or return None if invalid."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def wall_elapsed_seconds(start: datetime, end: datetime, *, label: str = "metric") -> float | None:
    """Return wall-clock elapsed seconds, or None (with warning) if the clock went backward."""
    seconds = (end.astimezone(UTC) - start.astimezone(UTC)).total_seconds()
    if seconds < 0:
        _log.warning(
            "Ignoring negative cross-step timing %s (start=%s end=%s)",
            label,
            format_utc_iso(start),
            format_utc_iso(end),
        )
        return None
    return round(seconds, 3)


def _as_non_negative_float(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val < 0:
        return None
    return round(val, 3)


def _as_non_negative_int(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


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
        "message": result.message,
        "degraded": list(result.degraded),
        "updated_at": format_utc_iso(now),
    }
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


def read_stage_timings(status_path: Path) -> dict[str, float] | None:
    """Return validated `stage_timings` from an existing deploy-run record, if present."""
    doc = read_deploy_status(status_path)
    if doc is None:
        return None
    raw = doc.get("stage_timings")
    if not is_object_dict(raw):
        return None
    parsed: dict[str, float] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        number = _as_non_negative_float(value)
        if number is not None:
            parsed[key] = number
    return parsed or None


def merge_deploy_status_fields(status_path: Path, fields: Mapping[str, object]) -> None:
    """Best-effort atomic update of top-level keys in a deploy-run status JSON file."""
    try:
        doc = read_deploy_status(status_path) or {}
        doc.update(fields)
        write_text_atomic(status_path, json.dumps(doc, indent=2) + "\n")
    except OSError:
        _log.warning("Could not update deploy status metrics at %s", status_path, exc_info=True)


def record_stage_timings(
    status_path: Path,
    *,
    release_id: str,
    sha: str,
    stage_timings: Mapping[str, float],
    now: datetime,
    extra: Mapping[str, object] | None = None,
) -> None:
    """Persist `stage_timings` into `state/deploy-runs/<release_id>.json` without failing stage."""
    fields: dict[str, object] = {
        "release_id": release_id,
        "commit_sha": sha,
        "stage_timings": dict(stage_timings),
        "staged_at": format_utc_iso(now),
    }
    if extra:
        fields.update(extra)
    merge_deploy_status_fields(status_path, fields)


def write_last_stop(layout: HostLayout, record: LastStopRecord) -> None:
    """Atomically write `last-stop.json`; never raise so metrics cannot break `meiva stop`."""
    payload: dict[str, object] = {
        "stopped_at": format_utc_iso(record.stopped_at),
        "quiesce_started_at": (
            None if record.quiesce_started_at is None else format_utc_iso(record.quiesce_started_at)
        ),
        "quiesce_s": record.quiesce_s,
        "quiesce_drained": record.quiesce_drained,
        "quiesce_remaining_turns": record.quiesce_remaining_turns,
        "stop_total_s": record.stop_total_s,
        "previous_release": record.previous_release,
    }
    try:
        write_text_atomic(layout.last_stop_path, json.dumps(payload, indent=2) + "\n")
    except OSError:
        _log.warning("Could not write %s", layout.last_stop_path, exc_info=True)


def read_last_stop(layout: HostLayout) -> LastStopRecord | None:
    """Read and validate `last-stop.json`, returning None with warning when corrupt."""
    path = layout.last_stop_path
    if not path.is_file():
        return None
    try:
        parsed = object_of(json.loads, path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _log.warning("Ignoring unreadable or corrupt %s", path, exc_info=True)
        return None
    if not is_object_dict(parsed):
        _log.warning("Ignoring non-object %s", path)
        return None
    stopped_at = parse_utc_iso(parsed.get("stopped_at"))
    if stopped_at is None:
        _log.warning("Ignoring %s with missing or invalid stopped_at", path)
        return None
    drained_raw = parsed.get("quiesce_drained")
    prev_raw = parsed.get("previous_release")
    return LastStopRecord(
        stopped_at=stopped_at,
        quiesce_started_at=parse_utc_iso(parsed.get("quiesce_started_at")),
        quiesce_s=_as_non_negative_float(parsed.get("quiesce_s")),
        quiesce_drained=drained_raw if isinstance(drained_raw, bool) else None,
        quiesce_remaining_turns=_as_non_negative_int(parsed.get("quiesce_remaining_turns")),
        stop_total_s=_as_non_negative_float(parsed.get("stop_total_s")),
        previous_release=prev_raw if isinstance(prev_raw, str) else None,
    )


def clear_last_stop(layout: HostLayout) -> None:
    """Delete `last-stop.json` if present; never raise on cleanup failure."""
    try:
        layout.last_stop_path.unlink(missing_ok=True)
    except OSError:
        _log.warning("Could not remove %s", layout.last_stop_path, exc_info=True)


def build_cross_step_downtime(
    last_stop: LastStopRecord,
    *,
    host_ready_at: datetime | None,
    services_ready_at: datetime | None,
    activate_started_at: datetime | None = None,
) -> dict[str, float]:
    """Compute cross-step downtime metrics from `last-stop.json`, omitting negative values."""
    metrics: dict[str, float] = {}
    if activate_started_at is not None:
        gap = wall_elapsed_seconds(
            last_stop.stopped_at, activate_started_at, label="pre_activate_gap_s"
        )
        if gap is not None:
            metrics["pre_activate_gap_s"] = gap
    if host_ready_at is not None:
        offline = wall_elapsed_seconds(
            last_stop.stopped_at, host_ready_at, label="offline_window_s"
        )
        if offline is not None:
            metrics["offline_window_s"] = offline
    if services_ready_at is not None:
        ready = wall_elapsed_seconds(
            last_stop.stopped_at, services_ready_at, label="offline_to_services_ready_s"
        )
        if ready is not None:
            metrics["offline_to_services_ready_s"] = ready
    if last_stop.quiesce_started_at is not None and host_ready_at is not None:
        freeze = wall_elapsed_seconds(
            last_stop.quiesce_started_at, host_ready_at, label="end_to_end_turn_freeze_s"
        )
        if freeze is not None:
            metrics["end_to_end_turn_freeze_s"] = freeze
    return metrics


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


def default_probe_url(url: str, timeout_s: float = 2.0) -> bool:
    try:
        response = httpx.get(url, timeout=timeout_s, trust_env=False)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


def default_health_probe(url: str, timeout_s: float = 2.0) -> HostHealth | None:
    try:
        response = httpx.get(url, timeout=timeout_s, trust_env=False)
    except httpx.HTTPError:
        return None
    if not (200 <= response.status_code < 300):
        return None
    try:
        return HostHealth.model_validate_json(response.content)
    except ValidationError:
        return None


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
