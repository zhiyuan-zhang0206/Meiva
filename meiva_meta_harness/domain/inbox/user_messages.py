# meiva:note
# Read-only scanner for local `state/agents/*/agent.db` user messages (`host_inbox` rows whose
# kind is `user` or `question_answer`) and effective labels (`user_agent_label`). Only opens
# existing databases through `AGENT_DB.read_if_installed` and never mutates schema or rows.

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Literal
from uuid import UUID

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_log = logging.getLogger(__name__)

# Slack subtracted from `since` before skipping an untouched agent.db by mtime.
_MTIME_SLACK_S = 60.0

type LocalUserMessageKind = Literal["user", "question_answer"]

_INBOX_ROWS: TypeAdapter[list[tuple[int, str, str, LocalUserMessageKind, str, str | None]]] = (
    TypeAdapter(list[tuple[int, str, str, LocalUserMessageKind, str, str | None]])
)
_LABEL_ROW: TypeAdapter[tuple[str | None]] = TypeAdapter(tuple[str | None])


@dataclass(frozen=True, slots=True)
class LocalUserMessage:
    agent: UUID
    inbox_id: int
    kind: LocalUserMessageKind
    principal: str
    operation_key: str
    received_at: datetime
    text: str
    label: str | None


@dataclass(frozen=True, slots=True)
class LocalUserMessagesRead:
    messages: tuple[LocalUserMessage, ...]
    watermark: datetime | None


def _no_label(_agent: UUID) -> str | None:
    return None


def _parse_agent_dir(name: str) -> UUID | None:
    try:
        return UUID(name)
    except ValueError:
        return None


def _parse_received_at(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _latest_mtime(db: Path) -> float | None:
    try:
        mtime = db.stat().st_mtime
    except OSError:
        return None
    try:
        wal_mtime = db.with_name("agent.db-wal").stat().st_mtime
    except OSError:
        return mtime
    return max(mtime, wal_mtime)


def _read_effective_label(conn: Connection, birth: str | None) -> str | None:
    row = object_of(conn.execute("SELECT label FROM user_agent_label").fetchone)
    if row is None:
        return birth
    (override,) = _LABEL_ROW.validate_python(row, strict=True)
    return override


def _read_agent_db(
    db: Path,
    agent: UUID,
    *,
    since_utc: datetime | None,
    timeout_s: float,
    birth_label: Callable[[UUID], str | None],
) -> list[LocalUserMessage]:
    with AGENT_DB.read_if_installed(db, timeout_s=timeout_s) as conn:
        if conn is None:
            return []
        label = _read_effective_label(conn, birth_label(agent))
        raw_rows = conn.execute(
            """
            SELECT id, principal, operation_key, kind, content, received_at
            FROM host_inbox
            WHERE kind IN ('user', 'question_answer')
            ORDER BY id ASC
            """
        ).fetchall
        rows = _INBOX_ROWS.validate_python(object_of(raw_rows), strict=True)
    found: list[LocalUserMessage] = []
    for inbox_id, principal, operation_key, kind, content, raw_received_at in rows:
        if raw_received_at is None:
            continue
        received_at = _parse_received_at(raw_received_at)
        if received_at is None:
            _log.warning(
                "Skipping host_inbox row %s of agent %s with invalid received_at",
                inbox_id,
                agent,
            )
            continue
        if since_utc is not None and received_at <= since_utc:
            continue
        found.append(
            LocalUserMessage(
                agent=agent,
                inbox_id=inbox_id,
                kind=kind,
                principal=principal,
                operation_key=operation_key,
                received_at=received_at,
                text=content,
                label=label,
            )
        )
    return found


def read_local_user_messages(
    agent_state_dir: Path,
    *,
    since: datetime | None = None,
    limit: int = 5_000,
    timeout_s: float = 2.0,
    birth_label: Callable[[UUID], str | None] = _no_label,
) -> LocalUserMessagesRead:
    """Read local `host_inbox` user and question-answer rows strictly after `since`."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    since_utc = (
        None
        if since is None
        else (since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC))
    )
    cutoff_mtime = None if since_utc is None else since_utc.timestamp() - _MTIME_SLACK_S
    if not agent_state_dir.is_dir():
        return LocalUserMessagesRead(messages=(), watermark=since_utc)
    try:
        entries = sorted(agent_state_dir.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        _log.warning(
            "Could not scan agent state directory %s: %s", agent_state_dir, type(exc).__name__
        )
        return LocalUserMessagesRead(messages=(), watermark=since_utc)

    collected: list[LocalUserMessage] = []
    for entry in entries:
        agent = _parse_agent_dir(entry.name)
        if agent is None:
            continue
        db = entry / "agent.db"
        mtime = _latest_mtime(db)
        if mtime is None:
            continue
        if cutoff_mtime is not None and mtime < cutoff_mtime:
            continue
        try:
            collected.extend(
                _read_agent_db(
                    db,
                    agent,
                    since_utc=since_utc,
                    timeout_s=timeout_s,
                    birth_label=birth_label,
                )
            )
        except (OSError, SQLiteError, ValueError, RuntimeError) as exc:
            _log.warning("Skipping unreadable agent.db for %s: %s", agent, type(exc).__name__)

    collected.sort(key=lambda item: (item.received_at, str(item.agent), item.inbox_id))
    selected = tuple(collected[:limit])
    if selected:
        watermark: datetime | None = selected[-1].received_at
    else:
        watermark = since_utc
    return LocalUserMessagesRead(messages=selected, watermark=watermark)
