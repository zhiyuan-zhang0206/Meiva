"""Read the Host's local attention evidence for a snapshot window."""

import sqlite3
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from base.host.boundary.untyped import object_sequence

from .model import LOOKBACK, FocusEvent


class FocusSpan(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    span_id: Annotated[str, Field(min_length=1)]
    client_id: Annotated[str, Field(min_length=1)]
    agent_uuid: UUID | None
    started_at: AwareDatetime
    ended_at: AwareDatetime

    def events(self) -> tuple[FocusEvent, ...]:
        first = FocusEvent(at=self.started_at, client_id=self.client_id, agent_uuid=self.agent_uuid)
        if self.agent_uuid is None or self.ended_at <= self.started_at:
            return (first,)
        return first, FocusEvent(at=self.ended_at, client_id=self.client_id, agent_uuid=None)


class UserSendRow(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: Annotated[int, Field(gt=0)]
    agent_uuid: UUID
    at: AwareDatetime


_FOCUS_ROWS = TypeAdapter(tuple[str, str, str | None, str, str])
_SEND_ROWS = TypeAdapter(tuple[int, str, str])


def _utc_text(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def read_host_focus_spans(
    conn: sqlite3.Connection,
    *,
    host: str,
    since: datetime,
    until: datetime,
) -> tuple[FocusSpan, ...]:
    rows = object_sequence(
        conn.execute(
            """
        SELECT span_id, client_id, agent_uuid, started_at, ended_at
        FROM user_attention_spans
        WHERE source_host = ? AND ended_at >= ? AND started_at < ?
        ORDER BY started_at, span_id
        """,
            (host, _utc_text(since - LOOKBACK), _utc_text(until)),
        ).fetchall()
    )
    result: list[FocusSpan] = []
    for raw in rows:
        span_id, client_id, agent, started, ended = _FOCUS_ROWS.validate_python(raw, strict=True)
        result.append(
            FocusSpan(
                span_id=span_id,
                client_id=client_id,
                agent_uuid=None if agent is None else UUID(agent),
                started_at=datetime.fromisoformat(started),
                ended_at=datetime.fromisoformat(ended),
            )
        )
    return tuple(result)


def read_host_user_sends(
    conn: sqlite3.Connection,
    *,
    since: datetime,
    until: datetime,
) -> tuple[UserSendRow, ...]:
    rows = object_sequence(
        conn.execute(
            "SELECT id, agent_uuid, sent_at FROM user_sends "
            "WHERE sent_at >= ? AND sent_at < ? ORDER BY sent_at, id",
            (_utc_text(since - LOOKBACK), _utc_text(until)),
        ).fetchall()
    )
    result: list[UserSendRow] = []
    for raw in rows:
        row_id, agent, at = _SEND_ROWS.validate_python(raw, strict=True)
        result.append(UserSendRow(id=row_id, agent_uuid=UUID(agent), at=datetime.fromisoformat(at)))
    return tuple(result)
