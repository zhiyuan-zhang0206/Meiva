# meiva:note
# Packaging, relocation, path rewriting, and restoration of external harness session
# records and transcripts (Claude Code, Antigravity, Codex) across cross-machine transfers.
#
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import re
import sqlite3
from bisect import bisect_right
from collections import Counter
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TypeGuard

from base import paths
from base.host.atomic_io import fsync_parent, write_bytes_atomic
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness import encode_items
from base.lm.harness.registry import FileSessionRegistry, SessionRecord, record_from_payload
from base.paths.private_dir import ensure_private_dir
from ops.agent_transfer.agy_transfer import apply_antigravity_transfer, collect_antigravity_files
from ops.agent_transfer.bundle_plan import validate_relpath
from ops.agent_transfer.errors import WorkspaceTransferCorruptError, WorkspaceTransferError
from ops.rpc_schemas.transfer import HarnessTransferFile, HarnessTransferPayload

_log = logging.getLogger(__name__)

_CODEX_HISTORY_TABLES = {
    "thread_turns": ("thread_id", "turn_id"),
    "thread_items": ("thread_id", "turn_id", "item_id"),
    "thread_realtime_items": ("thread_id", "item_id"),
    "thread_history_projection_state": ("thread_id",),
}
_CODEX_OFFSET_COLUMNS = (
    "rollout_byte_offset",
    "rollout_end_byte_offset",
    "next_rollout_byte_offset",
)
_CODEX_SESSION_DIRS = ("sessions", "archived_sessions")


def claude_project_slug(cwd: str) -> str:
    return re.sub(r"[/\\.]", "-", cwd)


def _collect_claude_files(
    u_home: Path,
    from_cwd: str,
    session_id: str,
    files: list[HarnessTransferFile],
    extra: dict[str, object],
    *,
    history_only: bool,
    indexed_record: bool,
) -> None:
    from_slug = claude_project_slug(from_cwd)
    extra["from_slug"] = from_slug
    claude_projects_dir = u_home / ".claude" / "projects" / from_slug
    transcript_file = claude_projects_dir / f"{session_id}.jsonl"
    if not indexed_record and transcript_file.is_file():
        try:
            files.append(
                HarnessTransferFile(
                    relpath=f"projects/{from_slug}/{session_id}.jsonl",
                    content_b64=base64.b64encode(transcript_file.read_bytes()).decode("ascii"),
                )
            )
        except OSError:
            _log.warning("failed to read claude transcript %s", transcript_file, exc_info=True)

    session_sub_dir = claude_projects_dir / session_id
    if session_sub_dir.is_dir() and not history_only:
        for root, _, filenames in os.walk(session_sub_dir):
            for fn in sorted(filenames):
                fp = Path(root) / fn
                try:
                    rel = fp.relative_to(claude_projects_dir).as_posix()
                    files.append(
                        HarnessTransferFile(
                            relpath=f"projects/{from_slug}/{rel}",
                            content_b64=base64.b64encode(fp.read_bytes()).decode("ascii"),
                        )
                    )
                except OSError:
                    _log.warning("failed to read claude session file %s", fp, exc_info=True)


def _connect_codex_store(path: Path, *, writable: bool) -> sqlite3.Connection:
    mode = "rw" if writable else "ro"
    try:
        return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)
    except sqlite3.Error as exc:
        raise WorkspaceTransferError(f"Cannot open Codex {path.name}: {exc}") from exc


def _codex_columns(cur: sqlite3.Cursor) -> list[str]:
    description = cur.description
    if description is None:
        raise RuntimeError("Codex SQLite query did not return columns")
    return [str(col[0]) for col in description]


def _is_sqlite_row(row: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(row, tuple)


def _checked_sqlite_row(row: object) -> tuple[object, ...]:
    if not _is_sqlite_row(row):
        raise TypeError("Codex SQLite query did not return a tuple")
    return row


def _codex_row(columns: list[str], row: object) -> dict[str, object]:
    return dict(zip(columns, _checked_sqlite_row(row), strict=True))


def _collect_codex_thread_history(
    path: Path, session_id: str
) -> dict[str, list[dict[str, object]]] | None:
    if not path.exists():
        return None
    history: dict[str, list[dict[str, object]]] = {}
    with closing(_connect_codex_store(path, writable=False)) as conn, conn:
        _ = conn.execute("BEGIN")
        for table in _CODEX_HISTORY_TABLES:
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (table,)
                ).fetchone()
                is None
            ):
                continue
            cur = conn.execute(f"SELECT * FROM {table} WHERE thread_id = ?", (session_id,))  # noqa: S608
            columns = _codex_columns(cur)
            rows = object_of(cur.fetchall)
            if not is_object_list(rows):
                raise RuntimeError("Codex SQLite query did not return a list")
            history[table] = [_codex_row(columns, row) for row in rows]
    return history


def _query_codex_thread_row(path: Path, session_id: str) -> dict[str, object] | None:
    if not path.exists():
        return None
    with closing(_connect_codex_store(path, writable=False)) as conn:
        cur = conn.execute("SELECT * FROM threads WHERE id = ?", (session_id,))
        row = object_of(cur.fetchone)
        if row is not None:
            return _codex_row(_codex_columns(cur), row)
    return None


def _codex_rollout_name(name: str, session_id: str) -> bool:
    return name.startswith("rollout-") and name.removesuffix(".zst").endswith(
        f"-{session_id}.jsonl"
    )


def _codex_rollout_path(root: Path, relative: str, session_id: str) -> Path:
    path = Path(relative)
    if (
        len(path.parts) < 2
        or path.parts[0] not in _CODEX_SESSION_DIRS
        or ".." in path.parts
        or not _codex_rollout_name(path.name, session_id)
        or (root / path).resolve() != root / path
    ):
        raise WorkspaceTransferCorruptError("Codex rollout path belongs outside its session")
    return root / path


def _find_codex_rollout(
    root: Path, session_id: str, thread_row: dict[str, object] | None
) -> Path | None:
    raw = thread_row.get("rollout_path") if thread_row is not None else None
    if isinstance(raw, str) and raw:
        candidate = Path(raw)
        if candidate.is_relative_to(root) and candidate.is_file():
            return _codex_rollout_path(root, candidate.relative_to(root).as_posix(), session_id)
    for folder in _CODEX_SESSION_DIRS:
        for candidate in sorted((root / folder).rglob("rollout-*"), reverse=True):
            if _codex_rollout_name(candidate.name, session_id) and candidate.is_file():
                return _codex_rollout_path(root, candidate.relative_to(root).as_posix(), session_id)
    return None


def _index_entry_id(line: str) -> object:
    try:
        row = object_of(json.loads, line)
    except json.JSONDecodeError:
        return None
    return row.get("id") if is_object_dict(row) else None


def _read_codex_index(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            return stream.read()
    except FileNotFoundError:
        return ""


@contextmanager
def _codex_session_lock(root: Path, session_id: str) -> Generator[None]:
    if not re.fullmatch(r"[A-Za-z0-9-]+", session_id):
        raise WorkspaceTransferCorruptError("Codex session id is invalid")
    directory = root / ".meiva-transfer-locks"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / session_id).open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _collect_codex_files(
    u_home: Path,
    session_id: str,
    files: list[HarnessTransferFile],
    extra: dict[str, object],
    *,
    history_only: bool,
) -> None:
    root = (u_home / ".codex").resolve()
    if not root.exists():
        return
    try:
        with _codex_session_lock(root, session_id):
            _seal_codex_session(root, session_id, files, extra, history_only=history_only)
    except (OSError, UnicodeError, sqlite3.Error) as exc:
        raise WorkspaceTransferError(f"Cannot seal Codex session {session_id}: {exc}") from exc


def _seal_codex_session(
    root: Path,
    session_id: str,
    files: list[HarnessTransferFile],
    extra: dict[str, object],
    *,
    history_only: bool,
) -> None:
    thread = _query_codex_thread_row(root / "state_5.sqlite", session_id)
    rollout = _find_codex_rollout(root, session_id, thread)
    if rollout is None:
        return
    relative = rollout.relative_to(root).as_posix()
    files.append(
        HarnessTransferFile(
            relpath=relative,
            content_b64=base64.b64encode(rollout.read_bytes()).decode("ascii"),
        )
    )
    extra["rel_rollout"] = relative
    if history_only:
        return
    if thread is not None:
        extra["thread_row"] = thread
    index = _read_codex_index(root / "session_index.jsonl")
    extra["session_index_lines"] = [
        line.rstrip("\r") for line in index.split("\n") if _index_entry_id(line) == session_id
    ]
    extra["thread_history"] = _collect_codex_thread_history(
        root / "thread_history_1.sqlite", session_id
    )


# meiva:note
# Collect every external harness session record of the agent
# ($MEIVA_HOME/harness/sessions/{agent_id}.{harness}.json) with the transcript files of its CLI
# from the user's home directory, one immutable `HarnessTransferPayload` per harness, for the
# workspace transfer bundle. A record is carried only when its transcript was found: a pointer to a
# transcript that did not come along would resume nothing.
#
# Only the session of `current_harness` is carried whole, because only it is resumed on the target.
# The session of any other harness (the agent's earlier epochs) is carried as `history_only`: just the
# record file the timeline reads for that epoch, so `timeline --epoch previous` still shows it on the
# target, without the CLI's resume state (the conversation databases, scratch and tool output, which
# can be hundreds of MB and are the bulk of an old Antigravity session). Its registry record stays on
# the source with that resume state, so it is also named in the second list, as are the harnesses
# with no transcript support (`_TRANSFERABLE` names the ones with a collector) or whose transcript
# is missing.
def collect_harness_transfers(
    *,
    home: Path,
    agent_id: int,
    current_harness: str,
    indexed_history: frozenset[tuple[str, str]] = frozenset(),
    indexed_active_claude: str | None = None,
    user_home: Path | None = None,
) -> tuple[list[HarnessTransferPayload], list[str]]:
    try:
        records = FileSessionRegistry(paths.harness_sessions_dir(home=home)).records(agent_id)
    except (OSError, ValueError, TypeError) as exc:
        raise WorkspaceTransferCorruptError(
            f"Cannot seal session registry of agent {agent_id}"
        ) from exc
    u_home = user_home if user_home is not None else home.parent
    carried: list[HarnessTransferPayload] = []
    left_behind: list[str] = []
    for record in records:
        history_only = record.harness != current_harness
        if history_only and (record.harness, record.session_id) in indexed_history:
            left_behind.append(record.harness)
            continue
        payload = _collect_one(
            record,
            home=home,
            u_home=u_home,
            history_only=history_only,
            indexed_record=record.harness == "claude_code"
            and record.session_id == indexed_active_claude,
        )
        if payload is None or history_only:
            left_behind.append(record.harness)
        if payload is not None:
            carried.append(payload)
    return carried, left_behind


_TRANSFERABLE = ("claude_code", "antigravity", "codex")


def _collect_one(
    record: SessionRecord, *, home: Path, u_home: Path, history_only: bool, indexed_record: bool
) -> HarnessTransferPayload | None:
    if record.harness not in _TRANSFERABLE or not record.session_id:
        return None
    session_record: dict[str, object] = {
        **asdict(record),
        "background": encode_items(record.background),
    }
    from_cwd = record.cwd or str(paths.workspace_path(home, record.agent_id))
    files: list[HarnessTransferFile] = []
    extra: dict[str, object] = {}
    if record.harness == "claude_code":
        _collect_claude_files(
            u_home,
            from_cwd,
            record.session_id,
            files,
            extra,
            history_only=history_only,
            indexed_record=indexed_record,
        )
    elif record.harness == "antigravity":
        collect_antigravity_files(u_home, record.session_id, files, history_only=history_only)
    else:
        _collect_codex_files(u_home, record.session_id, files, extra, history_only=history_only)
    if not files and not extra:
        return None
    _ = extra.setdefault("from_cwd", from_cwd)
    return HarnessTransferPayload(
        harness=record.harness,
        session_record=session_record,
        files=files,
        extra=extra,
        history_only=history_only,
    )


def _apply_claude_transfer(
    u_home: Path,
    payload: HarnessTransferPayload,
    from_cwd: str,
    to_cwd: str,
) -> None:
    from_slug = str(payload.extra.get("from_slug") or claude_project_slug(from_cwd))
    to_slug = claude_project_slug(to_cwd)

    for f in payload.files:
        rel = f.relpath
        prefix = f"projects/{from_slug}/"
        if rel.startswith(prefix):
            rel = f"projects/{to_slug}/" + rel[len(prefix) :]
        target_fp = private_claude_transfer_target(u_home, to_slug, rel)
        content = base64.b64decode(f.content_b64)
        if target_fp.suffix == ".jsonl":
            text = content.decode("utf-8", errors="replace")
            if from_cwd:
                text = text.replace(from_cwd, to_cwd)
            content = text.encode("utf-8")
        write_bytes_atomic(target_fp, content, mode=0o600)


def private_claude_transfer_target(user_home: Path, slug: str, relative: str) -> Path:
    parts = Path(validate_relpath(relative)).parts
    if len(parts) < 3 or parts[:2] != ("projects", slug):
        raise WorkspaceTransferCorruptError("Claude transfer path is outside the target project")
    parent = ensure_private_dir(user_home / ".claude")
    for part in parts[:-1]:
        parent = ensure_private_dir(parent / part)
    return parent / parts[-1]


def _apply_codex_session_index(root: Path, lines: list[object], session_id: str) -> None:
    for line in lines:
        if (
            not isinstance(line, str)
            or "\n" in line
            or "\r" in line
            or _index_entry_id(line) != session_id
        ):
            raise WorkspaceTransferCorruptError(
                "Codex session index entry belongs to another thread"
            )

    index = root / "session_index.jsonl"
    lock = root / "session_index.jsonl.lock"
    # meiva:note
    # Codex uses this permanent lock inode for appends and atomic rewrites. Take its lock
    # before reading, so moving one thread cannot erase a concurrent name for another.
    with lock.open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = _read_codex_index(index)
        remaining = "".join(
            line
            for line in current.splitlines(keepends=True)
            if _index_entry_id(line) != session_id
        )
        ending = "\n" if lines and remaining and not remaining.endswith("\n") else ""
        updated = remaining + ending + "".join(f"{line}\n" for line in lines)
        if updated != current:
            write_bytes_atomic(index, updated.encode("utf-8"), sync_parent=True)


def _sqlite_column(column: str) -> str:
    return '"' + column.replace('"', '""') + '"'


@dataclass(frozen=True)
class _CodexSqliteRows:
    table: str
    primary_key: tuple[str, ...]
    rows: list[dict[str, object]]

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(self.rows[0]) if self.rows else ()

    @property
    def session_column(self) -> str:
        return self.primary_key[0]

    def validate_schema(self, conn: sqlite3.Connection) -> None:
        cur = conn.execute(
            "SELECT name, pk FROM pragma_table_xinfo(?) WHERE hidden = 0 ORDER BY pk",
            (self.table,),
        )
        schema = [_codex_row(["name", "pk"], row) for row in object_sequence(cur.fetchall())]
        actual_key = tuple(col["name"] for col in schema if col["pk"] != 0)
        if actual_key != self.primary_key:
            raise WorkspaceTransferError(
                f"Codex target table {self.table} requires primary key {self.primary_key}"
            )
        columns = set(self.columns)
        missing = columns - {col["name"] for col in schema}
        if missing:
            raise WorkspaceTransferError(
                f"Codex target table {self.table} lacks writable columns {sorted(missing)}"
            )
        if self.rows and (
            not columns.issuperset(self.primary_key)
            or any(row.keys() != columns for row in self.rows)
        ):
            raise WorkspaceTransferCorruptError(f"Invalid Codex row columns for {self.table}")

    def clear(self, conn: sqlite3.Connection, session_id: str) -> None:
        _ = conn.execute(
            f"DELETE FROM {self.table} WHERE {self.session_column} = ?",  # noqa: S608
            (session_id,),
        )

    def insert(self, conn: sqlite3.Connection, *, upsert_thread: bool) -> None:
        if not self.rows:
            return
        columns = self.columns
        names = tuple(map(_sqlite_column, columns))
        fields = ", ".join(names)
        placeholders = ", ".join("?" for _ in names)
        statement = f"INSERT OR ABORT INTO {self.table} ({fields}) VALUES ({placeholders})"  # noqa: S608
        if upsert_thread:
            assignments = ", ".join(f"{key} = excluded.{key}" for key in names if key != '"id"')
            statement += f" ON CONFLICT(id) DO UPDATE SET {assignments}"
        _ = conn.executemany(statement, (tuple(row[name] for name in columns) for row in self.rows))

    def verify(self, conn: sqlite3.Connection, session_id: str) -> None:
        columns = self.columns
        fields = ", ".join(map(_sqlite_column, columns)) if columns else self.session_column
        cur = conn.execute(
            f"SELECT {fields} FROM {self.table} WHERE {self.session_column} = ?",  # noqa: S608
            (session_id,),
        )
        actual = Counter(
            _sqlite_values(_checked_sqlite_row(row)) for row in object_sequence(cur.fetchall())
        )
        expected = Counter(
            _sqlite_values(tuple(row[name] for name in columns)) for row in self.rows
        )
        if actual != expected:
            raise WorkspaceTransferError(
                f"Codex target table {self.table} did not preserve its session rows"
            )


def _sqlite_values(row: tuple[object, ...]) -> tuple[tuple[type[object], object], ...]:
    return tuple((type(value), value) for value in row)


@dataclass(frozen=True)
class _CodexRollout:
    path: Path
    content: bytes
    replacement_ends: tuple[int, ...]
    delta: int

    def relocate_history_row(self, row: dict[str, object]) -> dict[str, object]:
        relocated = dict(row)
        for column in _CODEX_OFFSET_COLUMNS:
            if isinstance(offset := row.get(column), int):
                relocated[column] = (
                    offset + bisect_right(self.replacement_ends, offset) * self.delta
                )
        return relocated


def _codex_rollout(
    root: Path, payload: HarnessTransferPayload, session_id: str, from_cwd: str, to_cwd: str
) -> _CodexRollout:
    relative = payload.extra.get("rel_rollout")
    if (
        not isinstance(relative, str)
        or len(payload.files) != 1
        or payload.files[0].relpath != relative
    ):
        raise WorkspaceTransferCorruptError("Codex bundle must name its single rollout")
    rollout = _codex_rollout_path(root, relative, session_id)
    content = base64.b64decode(payload.files[0].content_b64, validate=True)
    if rollout.suffix == ".zst" or not from_cwd or from_cwd == to_cwd:
        return _CodexRollout(rollout, content, (), 0)
    source = json.dumps(from_cwd, ensure_ascii=False)[1:-1].encode()
    target = json.dumps(to_cwd, ensure_ascii=False)[1:-1].encode()
    replacements = tuple(match.end() for match in re.finditer(re.escape(source), content))
    return _CodexRollout(
        rollout, content.replace(source, target), replacements, len(target) - len(source)
    )


def _write_codex_rollout(root: Path, rollout: _CodexRollout) -> None:
    rollout.path.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(rollout.path, rollout.content, sync_parent=True)
    for directory in rollout.path.parents:
        fsync_parent(directory)
        if directory == root:
            break


@contextmanager
def _codex_write_connection(path: Path, *, dry_run: bool) -> Generator[sqlite3.Connection]:
    with closing(_connect_codex_store(path, writable=True)) as live:
        if not dry_run:
            yield live
            return
        # meiva:link gateway/agents/docs/agent-transfer.md
        with closing(sqlite3.connect("")) as scratch:
            with live, closing(_connect_codex_store(path, writable=False)) as reader:
                _ = live.execute("BEGIN IMMEDIATE")
                reader.backup(scratch)
            yield scratch


def _write_codex_store(
    path: Path,
    batches: list[_CodexSqliteRows],
    session_id: str,
    *,
    upsert_thread: bool = False,
    dry_run: bool,
) -> None:
    with _codex_write_connection(path, dry_run=dry_run) as conn, conn:
        _ = conn.execute("PRAGMA synchronous = FULL")
        _ = conn.execute("PRAGMA foreign_keys = ON")
        _ = conn.execute("BEGIN IMMEDIATE")
        for batch in batches:
            batch.validate_schema(conn)
        if not upsert_thread:
            for batch in reversed(batches):
                batch.clear(conn, session_id)
        for batch in batches:
            batch.insert(conn, upsert_thread=upsert_thread)
        for batch in batches:
            batch.verify(conn, session_id)


def _codex_history_batches(
    history: object, session_id: str, rollout: _CodexRollout
) -> list[_CodexSqliteRows]:
    if history is None:
        return []
    if not is_object_dict(history) or history.keys() - _CODEX_HISTORY_TABLES.keys():
        raise WorkspaceTransferCorruptError("Codex thread history declares invalid tables")
    batches: list[_CodexSqliteRows] = []
    for table, key in _CODEX_HISTORY_TABLES.items():
        if table not in history:
            continue
        raw = history[table]
        if not is_object_list(raw):
            raise WorkspaceTransferCorruptError("Codex thread history rows must be a list")
        rows: list[dict[str, object]] = []
        for row in raw:
            if not is_object_dict(row) or row.get("thread_id") != session_id:
                raise WorkspaceTransferCorruptError("Codex history row belongs to another thread")
            rows.append(rollout.relocate_history_row(row))
        batches.append(_CodexSqliteRows(table, key, rows))
    return batches


def _restore_codex_sqlite(
    root: Path,
    payload: HarnessTransferPayload,
    *,
    session_id: str,
    rollout: _CodexRollout,
    to_cwd: str,
    dry_run: bool,
) -> None:
    thread = payload.extra.get("thread_row")
    if thread is not None:
        if not is_object_dict(thread) or thread.get("id") != session_id:
            raise WorkspaceTransferCorruptError("Codex state row belongs to another thread")
        values = {**thread, "cwd": to_cwd, "rollout_path": str(rollout.path)}
        _write_codex_store(
            root / "state_5.sqlite",
            [_CodexSqliteRows("threads", ("id",), [values])],
            session_id,
            upsert_thread=True,
            dry_run=dry_run,
        )
    history = _codex_history_batches(payload.extra.get("thread_history"), session_id, rollout)
    if history:
        _write_codex_store(root / "thread_history_1.sqlite", history, session_id, dry_run=dry_run)


def verify_target_harness_storage(home: Path, payload: HarnessTransferPayload) -> None:
    # meiva:link gateway/agents/docs/agent-transfer.md
    if payload.harness != "codex":
        return
    root = (home.parent / ".codex").resolve()
    record = record_from_payload(payload.session_record, source="the transfer bundle")
    session_id = record.session_id
    if not session_id:
        raise WorkspaceTransferCorruptError("Codex session id is invalid")
    to_cwd = str(paths.workspace_path(home, record.agent_id))
    from_cwd = record.cwd or str(payload.extra.get("from_cwd") or "")
    rollout = _codex_rollout(root, payload, session_id, from_cwd, to_cwd)
    try:
        _restore_codex_sqlite(
            root, payload, session_id=session_id, rollout=rollout, to_cwd=to_cwd, dry_run=True
        )
    except sqlite3.Error as exc:
        raise WorkspaceTransferError(f"Cannot stage Codex session {session_id}: {exc}") from exc


def _apply_codex_transfer(
    u_home: Path,
    payload: HarnessTransferPayload,
    from_cwd: str,
    to_cwd: str,
) -> None:
    root = (u_home / ".codex").resolve()
    session_id = payload.session_record.get("session_id")
    if not isinstance(session_id, str):
        raise WorkspaceTransferCorruptError("Codex session id is invalid")
    lines = payload.extra.get("session_index_lines")
    if lines is not None and not is_object_list(lines):
        raise WorkspaceTransferCorruptError("Codex bundle contains an invalid session index")
    try:
        with _codex_session_lock(root, session_id):
            rollout = _codex_rollout(root, payload, session_id, from_cwd, to_cwd)
            _write_codex_rollout(root, rollout)

            _restore_codex_sqlite(
                root, payload, session_id=session_id, rollout=rollout, to_cwd=to_cwd, dry_run=False
            )
            if lines is not None:
                _apply_codex_session_index(root, lines, session_id)
    except (OSError, UnicodeError, sqlite3.Error) as exc:
        raise WorkspaceTransferError(f"Cannot restore Codex session {session_id}: {exc}") from exc


def _dispatch_harness_apply(
    harness: str,
    u_home: Path,
    payload: HarnessTransferPayload,
    from_cwd: str,
    to_cwd: str,
) -> None:
    match harness:
        case "claude_code":
            _apply_claude_transfer(u_home, payload, from_cwd, to_cwd)
        case "antigravity":
            apply_antigravity_transfer(u_home, payload, from_cwd, to_cwd)
        case "codex":
            _apply_codex_transfer(u_home, payload, from_cwd, to_cwd)
        case _:
            pass


# meiva:note
# Restore an external harness session record and its transcript files on `to_machine`,
# rewriting workspace paths in `cwd`, directory slugs, and index references so the external
# CLI seamlessly resumes history from its new location. A `history_only` payload restores the
# transcript files and no record: there is nothing on the target to resume, so no pointer is made.
def apply_harness_transfer(
    *,
    home: Path,
    payload: HarnessTransferPayload,
    to_machine: str = "",
    agent_id: int | None = None,
    user_home: Path | None = None,
) -> None:
    _ = to_machine
    record = record_from_payload(payload.session_record, source="the transfer bundle")
    if (
        record.agent_id <= 0
        or (agent_id is not None and record.agent_id != agent_id)
        or record.harness != payload.harness
    ):
        raise WorkspaceTransferCorruptError("Session record does not match the transferred agent")
    to_cwd = str(paths.workspace_path(home, record.agent_id))
    from_cwd = record.cwd or str(payload.extra.get("from_cwd") or "")
    u_home = user_home if user_home is not None else home.parent

    _dispatch_harness_apply(payload.harness, u_home, payload, from_cwd, to_cwd)
    if payload.history_only:
        return
    registry = FileSessionRegistry(paths.harness_sessions_dir(home=home))
    registry.save(replace(record, cwd=to_cwd))
    fsync_parent(registry.path(record.agent_id, record.harness))
    fsync_parent(registry.root)
    fsync_parent(registry.root.parent)
