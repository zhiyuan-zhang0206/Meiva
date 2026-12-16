from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TypeGuard
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from base.agents.inbox.attention.model import (
    LOOKBACK,
    FocusEvent,
    QuietHours,
    UserSend,
    segments,
    summarize,
)
from base.api_contracts.status import HostAttentionSummary
from base.api_contracts.web.attention import AttentionFocusIn
from base.db.sqlite.write import WriteConnectionRejectedError, read_transaction, write_transaction
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of, object_sequence
from base.log import logger

from .migrate import host_db_connection
from .outbox import append_sync_event
from .usage_balances import format_utc_us, parse_utc_iso


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _row_tuple(row: object) -> tuple[object, ...]:
    if not _is_row_tuple(row):
        raise TypeError("expected SQLite row tuple")
    return row


def _cell_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string SQLite cell, got {type(value).__name__}")
    return value


def _cell_opt_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int or None SQLite cell, got {type(value).__name__}")
    return value


def record_attention_focus(
    conn: sqlite3.Connection,
    *,
    host: str,
    client_id: str,
    agent_id: int | None,
    at: datetime,
    span_id: str,
) -> None:
    """Persist one operator focus sample to host_db and enqueue peer replication."""
    at_str = format_utc_us(at)

    def _write() -> None:
        _ = conn.execute(
            """
            INSERT OR IGNORE INTO operator_attention_spans (
                span_id, source_host, client_id, agent_id, started_at, ended_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (span_id, host, client_id, agent_id, at_str, at_str, at_str),
        )
        _ = append_sync_event(
            conn,
            kind="attention_span",
            entity_key=span_id,
            payload={
                "span_id": span_id,
                "source_host": host,
                "client_id": client_id,
                "agent_id": agent_id,
                "started_at": at_str,
                "ended_at": at_str,
                "updated_at": at_str,
            },
            updated_at=at_str,
        )

    if conn.in_transaction:
        _write()
        return
    with conn:
        _write()


def read_attention_focus_events(
    conn: sqlite3.Connection, *, since: datetime, until: datetime
) -> list[FocusEvent]:
    """Read replicated operator attention spans into FocusEvents covering [since - LOOKBACK, until]."""
    cutoff = format_utc_us(since - LOOKBACK)
    upper = format_utc_us(until)
    rows = object_sequence(
        conn.execute(
            """
            SELECT client_id, agent_id, started_at, ended_at
            FROM operator_attention_spans
            WHERE ended_at >= ? AND started_at <= ?
            ORDER BY started_at ASC, span_id ASC
            """,
            (cutoff, upper),
        ).fetchall()
    )
    events: list[FocusEvent] = []
    for raw in rows:
        row = _row_tuple(raw)
        client_id = _cell_str(row[0])
        agent_id = _cell_opt_int(row[1])
        started = parse_utc_iso(_cell_str(row[2]))
        ended = parse_utc_iso(_cell_str(row[3]))
        if started is None:
            continue
        if ended is not None and ended > started and agent_id is not None:
            events.append(FocusEvent(at=started, client_id=client_id, agent_id=agent_id))
            events.append(FocusEvent(at=ended, client_id=client_id, agent_id=None))
        else:
            events.append(FocusEvent(at=started, client_id=client_id, agent_id=agent_id))
    return events


def _valid_timezone(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        _ = ZoneInfo(raw.strip())
    except ZoneInfoNotFoundError:
        return None
    return raw.strip()


def _coerce_timezone(raw: object) -> str | tzinfo | None:
    if isinstance(raw, tzinfo):
        return raw
    return _valid_timezone(raw)


def read_attention_quiet_hours(
    conn: sqlite3.Connection,
    *,
    default_timezone: str | tzinfo | None = None,
) -> QuietHours:
    """Read optional timezone and quiet_hours from replicated operator_settings."""
    rows = object_sequence(
        conn.execute(
            "SELECT key, value_json FROM operator_settings WHERE key IN ('timezone', 'quiet_hours')"
        ).fetchall()
    )
    settings: dict[str, object] = {}
    for raw in rows:
        row = _row_tuple(raw)
        key = _cell_str(row[0])
        try:
            settings[key] = object_of(json.loads, _cell_str(row[1]))
        except ValueError:
            continue
    tz: str | tzinfo | None = _valid_timezone(settings.get("timezone"))
    start_hour, end_hour = 0, 6
    quiet_cfg = settings.get("quiet_hours")
    if is_object_dict(quiet_cfg):
        raw_start = quiet_cfg.get("start")
        raw_end = quiet_cfg.get("end")
        if (
            not isinstance(raw_start, bool)
            and isinstance(raw_start, int)
            and 0 <= raw_start <= 23
            and not isinstance(raw_end, bool)
            and isinstance(raw_end, int)
            and 0 <= raw_end <= 23
        ):
            start_hour, end_hour = raw_start, raw_end
        if tz is None:
            tz = _valid_timezone(quiet_cfg.get("timezone"))
    if tz is None and default_timezone is not None:
        tz = _coerce_timezone(default_timezone)
    return QuietHours(start_hour, end_hour, tz)


def summarize_host_attention(
    conn: sqlite3.Connection,
    *,
    sends: Sequence[UserSend],
    since: datetime,
    until: datetime,
    default_timezone: str | tzinfo | None = None,
) -> HostAttentionSummary:
    """Summarize operator attention from replicated spans, user sends, and quiet hours."""
    events = read_attention_focus_events(conn, since=since, until=until)
    quiet = read_attention_quiet_hours(conn, default_timezone=default_timezone)
    spans = segments(events, until=until)
    summary = summarize(spans, sends, since=since, until=until, quiet=quiet)
    return HostAttentionSummary(
        switches=summary.switches,
        looks=summary.segments,
        glances=summary.glances,
        looks_without_message=summary.view_only_segments,
        focused_seconds=round(summary.focused_seconds, 3),
        mean_look_seconds=(
            None if summary.mean_segment_seconds is None else round(summary.mean_segment_seconds, 3)
        ),
        quiet_seconds=(None if quiet.timezone is None else round(summary.quiet_seconds, 3)),
        messages=summary.sends,
    )


def read_user_send_rows(
    conn: sqlite3.Connection, *, since: datetime, until: datetime
) -> list[UserSend]:
    """Read operator chat send timestamps from the local turn-activity database."""
    rows = object_sequence(
        conn.execute(
            "SELECT sent_at, agent_id FROM user_sends "
            "WHERE sent_at >= ? AND sent_at <= ? ORDER BY sent_at, id",
            (format_utc_us(since - LOOKBACK), format_utc_us(until)),
        ).fetchall()
    )
    out: list[UserSend] = []
    for raw in rows:
        row = _row_tuple(raw)
        if len(row) < 2:
            continue
        parsed = parse_utc_iso(_cell_str(row[0]))
        agent_id = _cell_opt_int(row[1])
        if parsed is not None and agent_id is not None:
            out.append(UserSend(at=parsed, agent_id=agent_id))
    return out


_ATTENTION_TIMEOUT_S = 0.25


@dataclass(frozen=True, slots=True)
class HostAttentionService:
    turn_db: Path
    host_db: Path | None
    node: str
    darwin: bool
    clock: Callable[[], datetime]
    mint_span_id: Callable[[], str] | None = None
    default_timezone: str | tzinfo | None = None

    def init_user_sends(self, conn: sqlite3.Connection, cutoff: str) -> None:
        _ = conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_sends (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id INTEGER NOT NULL,
                sent_at TEXT NOT NULL,
                operation_key TEXT UNIQUE
            ) STRICT
            """
        )
        _ = conn.execute("CREATE INDEX IF NOT EXISTS user_sends_window ON user_sends (sent_at)")
        _ = conn.execute("DELETE FROM user_sends WHERE sent_at < ?", (cutoff,))

    def record_user_send(
        self, agent_id: int, at: datetime | None = None, *, operation_key: str | None = None
    ) -> None:
        if agent_id <= 0:
            return
        sent_at = self.clock() if at is None else at
        try:
            with write_transaction(
                self.turn_db, darwin=self.darwin, timeout_s=_ATTENTION_TIMEOUT_S
            ) as conn:
                _ = conn.execute(
                    "INSERT OR IGNORE INTO user_sends (agent_id, sent_at, operation_key) "
                    "VALUES (?, ?, ?)",
                    (agent_id, format_utc_us(sent_at), operation_key),
                )
        except (OSError, SQLiteError, WriteConnectionRejectedError):
            logger.warning("Unable to record operator send for attention summary")

    def _store_focus(self, request: AttentionFocusIn) -> None:
        if self.host_db is None or not self.host_db.is_file() or self.mint_span_id is None:
            raise ValueError("Host attention storage is unavailable")
        now = self.clock()
        span_id = self.mint_span_id()
        with host_db_connection(
            self.host_db, darwin=self.darwin, timeout_s=_ATTENTION_TIMEOUT_S
        ) as conn:
            record_attention_focus(
                conn,
                host=self.node,
                client_id=request.client_id,
                agent_id=request.agent_id,
                at=now,
                span_id=span_id,
            )

    async def record_focus(self, raw: bytes) -> tuple[int, bytes, str]:
        try:
            request = AttentionFocusIn.model_validate_json(raw)
        except ValueError:
            return 400, b'{"error":"invalid attention focus payload"}', "application/json"
        try:
            await asyncio.to_thread(self._store_focus, request)
        except (OSError, SQLiteError, ValueError, WriteConnectionRejectedError):
            return 503, b'{"error":"Host attention tracking is unavailable"}', "application/json"
        return 202, b'{"accepted":true}', "application/json"

    def summarize(self, now: datetime, duration: timedelta) -> HostAttentionSummary | None:
        if self.host_db is None or not self.host_db.is_file():
            return None
        since = now - duration
        sends: list[UserSend] = []
        try:
            with read_transaction(self.turn_db, timeout_s=_ATTENTION_TIMEOUT_S) as conn:
                sends = read_user_send_rows(conn, since=since, until=now)
        except (OSError, SQLiteError, WriteConnectionRejectedError, TypeError):
            sends = []
        with host_db_connection(
            self.host_db, read_only=True, timeout_s=_ATTENTION_TIMEOUT_S
        ) as host_conn:
            return summarize_host_attention(
                host_conn,
                sends=sends,
                since=since,
                until=now,
                default_timezone=self.default_timezone,
            )
