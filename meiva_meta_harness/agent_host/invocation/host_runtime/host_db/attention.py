from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from sqlite3 import Error as SQLiteError
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from base.api_contracts.host.status import HostAttentionSummary
from base.db.sqlite.schema import SchemaVersionError
from base.db.sqlite.write import WriteConnectionRejectedError
from base.log import logger
from meiva_meta_harness.browser_http.contracts.attention import AttentionFocusIn
from meiva_meta_harness.domain.inbox.attention.host_store import (
    FocusSpan,
    UserSendRow,
    read_host_focus_spans,
    read_host_user_sends,
)
from meiva_meta_harness.domain.inbox.attention.model import (
    FocusEvent,
    QuietHours,
    UserSend,
    segments,
    summarize,
)
from meiva_meta_harness.storage.schemas.host import HOST_DB
from meiva_meta_harness.storage.schemas.turn_activity import USER_SENDS_DB

from .migrate import host_db_connection
from .usage_balances import format_utc_us


def record_attention_focus(
    conn: sqlite3.Connection,
    *,
    host: str,
    client_id: str,
    agent_uuid: UUID | None,
    at: datetime,
    span_id: str,
) -> None:
    """Persist one local user focus sample."""
    at_str = format_utc_us(at)

    def _write() -> None:
        _ = conn.execute(
            """
            INSERT OR IGNORE INTO user_attention_spans (
                span_id, source_host, client_id, agent_uuid, started_at, ended_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                span_id,
                host,
                client_id,
                None if agent_uuid is None else str(agent_uuid),
                at_str,
                at_str,
                at_str,
            ),
        )

    if conn.in_transaction:
        _write()
        return
    with conn:
        _write()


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


def summarize_host_attention(
    events: Sequence[FocusEvent],
    sends: Sequence[UserSend],
    *,
    since: datetime,
    until: datetime,
    default_timezone: str | tzinfo | None = None,
) -> HostAttentionSummary:
    """Summarize the current snapshot's focus evidence and user sends."""
    quiet = QuietHours(0, 6, _coerce_timezone(default_timezone))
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


_ATTENTION_TIMEOUT_S = 0.25


class SendNotCountedError(RuntimeError):
    """The user's last send was delivered and is missing from the attention summary."""


@dataclass(slots=True)
class HostAttentionService:
    turn_db: Path
    host_db: Path
    node: str
    darwin: bool
    clock: Callable[[], datetime]
    mint_span_id: Callable[[], str] | None = None
    default_timezone: str | tzinfo | None = None
    _not_counted: str | None = field(default=None, init=False)
    """Why the last send was not recorded; None once one is."""

    def check(self) -> None:
        """Create or upgrade the send store, or find that it opens for writing and that the last
        send was recorded; raises when not. The user's own record is kept for good."""
        USER_SENDS_DB.ensure(self.turn_db, darwin=self.darwin, timeout_s=_ATTENTION_TIMEOUT_S)
        with USER_SENDS_DB.write(
            self.turn_db, darwin=self.darwin, timeout_s=_ATTENTION_TIMEOUT_S
        ) as conn:
            _ = conn.execute("SELECT agent_uuid, sent_at FROM user_sends LIMIT 1").fetchall()
        if self._not_counted is not None:
            raise SendNotCountedError(f"the last send was not recorded: {self._not_counted}")

    def record_user_send(self, agent_uuid: UUID, at: datetime | None = None) -> None:
        sent_at = self.clock() if at is None else at
        try:
            with USER_SENDS_DB.write(
                self.turn_db, darwin=self.darwin, timeout_s=_ATTENTION_TIMEOUT_S
            ) as conn:
                _ = conn.execute(
                    "INSERT INTO user_sends (agent_uuid, sent_at) VALUES (?, ?)",
                    (str(agent_uuid), format_utc_us(sent_at)),
                )
        except (OSError, SQLiteError, WriteConnectionRejectedError, SchemaVersionError) as error:
            self._not_counted = f"{type(error).__name__}: {error}"
            logger.warning("Unable to record user send for attention summary: {}", error)
        else:
            self._not_counted = None

    def _store_focus(self, request: AttentionFocusIn) -> None:
        if self.mint_span_id is None:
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
                agent_uuid=request.agent_uuid,
                at=now,
                span_id=span_id,
            )

    async def record_focus(self, request: AttentionFocusIn) -> tuple[int, bytes, str]:
        try:
            await asyncio.to_thread(self._store_focus, request)
        except (OSError, SQLiteError, ValueError, WriteConnectionRejectedError):
            return 503, b'{"error":"Host attention tracking is unavailable"}', "application/json"
        return 202, b'{"accepted":true}', "application/json"

    def read(
        self, since: datetime, until: datetime
    ) -> tuple[tuple[FocusSpan, ...], tuple[UserSendRow, ...]] | None:
        """The user's focus and sends; None while a store does not open, which is not "none"."""
        try:
            return self._read(since, until)
        except (OSError, SQLiteError, WriteConnectionRejectedError, SchemaVersionError) as error:
            logger.warning("Unable to read the user's attention: {}", error)
            return None

    def _read(
        self, since: datetime, until: datetime
    ) -> tuple[tuple[FocusSpan, ...], tuple[UserSendRow, ...]]:
        with USER_SENDS_DB.read(self.turn_db, timeout_s=_ATTENTION_TIMEOUT_S) as conn:
            sends = read_host_user_sends(conn, since=since, until=until)
        with HOST_DB.read(self.host_db, timeout_s=_ATTENTION_TIMEOUT_S) as conn:
            spans = read_host_focus_spans(conn, host=self.node, since=since, until=until)
        return spans, sends
