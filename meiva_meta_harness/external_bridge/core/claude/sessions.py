"""Discover Claude Code transcripts and live interactive session owners."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from base.api_contracts.harness.values import AttachedRunStatus
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    FileRow,
    RecordFile,
    RecordReadBudgetError,
)

_BUSY_STATUSES = frozenset({"busy", "running"})


@dataclass(frozen=True, slots=True)
class ClaudeSessionRecord:
    """One live entry from `<claude_home>/sessions/<pid>.json` (never reads `.key` files)."""

    pid: int
    session_id: str
    cwd: Path | None
    status: str | None
    kind: str | None
    entrypoint: str | None
    name: str | None
    started_at_ms: int | None
    inbox_socket: Path | None


def validate_session_id(session_id: str) -> str:
    cleaned = session_id.strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or cleaned.startswith(".")
    ):
        raise ValueError(f"Invalid Claude Code session ID: {session_id!r}")
    return cleaned


def claude_home_dir(home_dir: Path, environ: Mapping[str, str]) -> Path:
    raw = environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return home_dir / ".claude"


def find_claude_transcript(session_id: str, *, claude_home: Path) -> Path | None:
    validated = validate_session_id(session_id)
    projects = claude_home / "projects"
    if not projects.is_dir():
        return None
    matches = sorted(projects.glob(f"*/{validated}.jsonl"))
    if not matches:
        return None
    return max(matches, key=lambda path: (path.stat().st_mtime_ns, str(path)))


def default_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _opt_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _opt_int(value: object) -> int | None:
    return value if type(value) is int else None


def _parse_session_file(path: Path, *, expected_session_id: str) -> ClaudeSessionRecord | None:
    try:
        raw = object_of(json.loads, path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not is_object_dict(raw):
        return None
    if raw.get("sessionId") != expected_session_id:
        return None
    pid = _opt_int(raw.get("pid"))
    if pid is None or pid <= 0:
        return None
    cwd_raw = _opt_str(raw.get("cwd"))
    socket = _opt_str(raw.get("messagingSocketPath"))
    return ClaudeSessionRecord(
        pid=pid,
        session_id=expected_session_id,
        cwd=Path(cwd_raw) if cwd_raw is not None else None,
        status=_opt_str(raw.get("status")),
        kind=_opt_str(raw.get("kind")),
        entrypoint=_opt_str(raw.get("entrypoint")),
        name=_opt_str(raw.get("name")),
        started_at_ms=_opt_int(raw.get("startedAt")),
        inbox_socket=Path(socket) if socket is not None else None,
    )


def live_session_owners(
    session_id: str,
    *,
    claude_home: Path,
    pid_alive: Callable[[int], bool] | None = None,
) -> tuple[ClaudeSessionRecord, ...]:
    """Return all live PIDs currently owning `session_id` in `<claude_home>/sessions/`."""
    validated = validate_session_id(session_id)
    sessions_dir = claude_home / "sessions"
    if not sessions_dir.is_dir():
        return ()
    check_alive = default_pid_alive if pid_alive is None else pid_alive
    owners: list[ClaudeSessionRecord] = []
    for candidate in sorted(sessions_dir.glob("*.json")):
        record = _parse_session_file(candidate, expected_session_id=validated)
        if record is None or not check_alive(record.pid):
            continue
        owners.append(record)
    return tuple(owners)


def extract_session_status(
    owners: Sequence[ClaudeSessionRecord],
    *,
    has_transcript: bool,
    turn_running: bool,
    turn_open: bool,
) -> AttachedRunStatus:
    """`running` means foreground work only. Claude Code stays `busy` while a background
    sub-agent runs, so it also takes a turn that the record holds open."""
    if turn_running:
        return "running"
    if turn_open and any(owner.status in _BUSY_STATUSES for owner in owners):
        return "running"
    if owners or has_transcript:
        return "idle"
    return "unavailable"


def _cwd_from_row(raw: Mapping[str, object]) -> Path | None:
    if raw.get("type") == "relocated":
        relocated = _opt_str(raw.get("relocatedCwd"))
        if relocated is not None:
            return Path(relocated)
    cwd = _opt_str(raw.get("cwd"))
    return Path(cwd) if cwd is not None else None


def cwd_from_transcript(path: Path) -> Path | None:
    """Read the latest working directory recorded near the start or end of a transcript."""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size <= 0:
        return None
    record = RecordFile(path)
    last_cwd: Path | None = None

    def on_row(row: FileRow) -> None:
        nonlocal last_cwd
        found = _cwd_from_row(row.row)
        if found is not None:
            last_cwd = found

    try:
        head_end = record.stream_rows_after(
            0,
            on_row=on_row,
            end_limit=size,
            max_bytes=BLOCK_BYTES,
            max_row_bytes=MAX_BLOCK_BYTES,
        ).end
    except RecordReadBudgetError:
        head_end = 0
    except (OSError, ValueError):
        return last_cwd
    if size <= head_end:
        return last_cwd
    tail_start = max(head_end, size - min(MAX_BLOCK_BYTES, size))
    try:
        _ = record.stream_rows_after(
            tail_start,
            on_row=on_row,
            end_limit=size,
            max_row_bytes=MAX_BLOCK_BYTES,
        )
    except (OSError, RecordReadBudgetError, ValueError):
        return last_cwd
    return last_cwd
