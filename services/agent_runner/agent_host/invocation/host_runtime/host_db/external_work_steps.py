from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, TypeGuard

from base.host.boundary.untyped import object_of, object_sequence
from base.log.secret_text import redact_text

from .outbox import append_sync_event

WORK_STEP_KINDS: Final[frozenset[str]] = frozenset({"agent_reasoning", "agent_code", "code_output"})


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _require_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected integer column, got {type(value).__name__}")
    return value


def _optional_int(value: object) -> int | None:
    return None if value is None else _require_int(value)


def _require_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string column, got {type(value).__name__}")
    return value


def _optional_str(value: object) -> str | None:
    return None if value is None else _require_str(value)


def _optional_bool_int(value: object) -> bool | None:
    if value is None:
        return None
    return bool(_require_int(value))


def utc_iso_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class WorkStepInput:
    item_id: str
    kind: str
    payload: str
    source: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    activity_pending: bool | None = None

    def __post_init__(self) -> None:
        if not self.item_id.strip():
            raise ValueError("work step item_id must be non-empty")
        if self.kind not in WORK_STEP_KINDS:
            raise ValueError(f"work step kind must be one of {sorted(WORK_STEP_KINDS)}")


@dataclass(frozen=True, slots=True)
class ExternalWorkStepItem:
    id: int
    agent_uuid: str
    turn_key: str
    inbox_id: int | None
    display_id: int | None
    item_id: str
    kind: str
    payload: str
    source: str | None
    created_at: str | None
    started_at: str | None
    ended_at: str | None
    activity_pending: bool | None
    updated_at: str

    @classmethod
    def from_row(cls, raw_row: object) -> ExternalWorkStepItem:
        if not _is_row_tuple(raw_row) or len(raw_row) < 14:
            raise TypeError("expected external_agent_work_steps row tuple")
        return cls(
            id=_require_int(raw_row[0]),
            agent_uuid=_require_str(raw_row[1]),
            turn_key=_require_str(raw_row[2]),
            inbox_id=_optional_int(raw_row[3]),
            display_id=_optional_int(raw_row[4]),
            item_id=_require_str(raw_row[5]),
            kind=_require_str(raw_row[6]),
            payload=_require_str(raw_row[7]),
            source=_optional_str(raw_row[8]),
            created_at=_optional_str(raw_row[9]),
            started_at=_optional_str(raw_row[10]),
            ended_at=_optional_str(raw_row[11]),
            activity_pending=_optional_bool_int(raw_row[12]),
            updated_at=_require_str(raw_row[13]),
        )

    def to_wire_work_item(self, *, active: bool) -> dict[str, object]:
        item: dict[str, object] = {
            "item_id": self.item_id,
            "kind": self.kind,
            "payload": self.payload,
        }
        if self.source:
            item["source"] = self.source
        created = utc_iso_or_none(self.created_at)
        started = utc_iso_or_none(self.started_at)
        ended = utc_iso_or_none(self.ended_at)
        if created is not None:
            item["created_at"] = created
        if started is not None:
            item["started_at"] = started
        if ended is not None:
            item["ended_at"] = ended
        if active and self.activity_pending is not None:
            item["activity_pending"] = self.activity_pending
        return item


def upsert_work_steps(
    conn: sqlite3.Connection,
    *,
    agent_uuid: str,
    turn_key: str,
    steps: Sequence[WorkStepInput],
    inbox_id: int | None = None,
    display_id: int | None = None,
    now: str,
) -> list[ExternalWorkStepItem]:
    if not turn_key.strip():
        raise ValueError("turn_key must be non-empty")
    if not steps:
        raise ValueError("steps must be non-empty")
    results: list[ExternalWorkStepItem] = []
    for step in steps:
        # meiva:note
        # A reported step is an external agent's tool output on its way into host.db and the peer
        # sync outbox: it loses its credentials here, as a host turn's own work item does.
        # meiva:link base/log/secret_text.py
        payload = redact_text(step.payload)
        pending_int = None if step.activity_pending is None else (1 if step.activity_pending else 0)
        created_at = utc_iso_or_none(step.created_at) or step.created_at
        started_at = utc_iso_or_none(step.started_at) or step.started_at
        ended_at = utc_iso_or_none(step.ended_at) or step.ended_at
        _ = conn.execute(
            """
            INSERT INTO external_agent_work_steps (
                agent_uuid, turn_key, inbox_id, display_id, item_id, kind, payload,
                source, created_at, started_at, ended_at, activity_pending, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_uuid, turn_key, item_id) DO UPDATE SET
                inbox_id = COALESCE(excluded.inbox_id, external_agent_work_steps.inbox_id),
                display_id = COALESCE(excluded.display_id, external_agent_work_steps.display_id),
                kind = excluded.kind,
                payload = excluded.payload,
                source = COALESCE(excluded.source, external_agent_work_steps.source),
                created_at = COALESCE(external_agent_work_steps.created_at, excluded.created_at),
                started_at = COALESCE(external_agent_work_steps.started_at, excluded.started_at),
                ended_at = COALESCE(excluded.ended_at, external_agent_work_steps.ended_at),
                activity_pending = excluded.activity_pending,
                updated_at = excluded.updated_at
            """,
            (
                agent_uuid,
                turn_key,
                inbox_id,
                display_id,
                step.item_id,
                step.kind,
                payload,
                step.source,
                created_at,
                started_at,
                ended_at,
                pending_int,
                now,
            ),
        )
        raw = object_of(
            conn.execute(
                """
                SELECT id, agent_uuid, turn_key, inbox_id, display_id, item_id, kind, payload,
                       source, created_at, started_at, ended_at, activity_pending, updated_at
                FROM external_agent_work_steps
                WHERE agent_uuid = ? AND turn_key = ? AND item_id = ?
                """,
                (agent_uuid, turn_key, step.item_id),
            ).fetchone
        )
        stored = ExternalWorkStepItem.from_row(raw)
        results.append(stored)
        _ = append_sync_event(
            conn,
            kind="external_work_step",
            entity_key=f"{agent_uuid}:{turn_key}:{step.item_id}",
            payload={
                "agent_uuid": stored.agent_uuid,
                "turn_key": stored.turn_key,
                "inbox_id": stored.inbox_id,
                "display_id": stored.display_id,
                "item_id": stored.item_id,
                "kind": stored.kind,
                "payload": stored.payload,
                "source": stored.source,
                "created_at": stored.created_at,
                "started_at": stored.started_at,
                "ended_at": stored.ended_at,
                "activity_pending": None
                if stored.activity_pending is None
                else (1 if stored.activity_pending else 0),
                "updated_at": stored.updated_at,
            },
            updated_at=now,
            compact_entity=True,
        )
    return results


def list_work_steps(
    conn: sqlite3.Connection, agent_uuid: str, *, turn_key: str | None = None
) -> list[ExternalWorkStepItem]:
    if turn_key is not None:
        rows = object_sequence(
            conn.execute(
                """
                SELECT id, agent_uuid, turn_key, inbox_id, display_id, item_id, kind, payload,
                       source, created_at, started_at, ended_at, activity_pending, updated_at
                FROM external_agent_work_steps
                WHERE agent_uuid = ? AND turn_key = ?
                ORDER BY id ASC
                """,
                (agent_uuid, turn_key),
            ).fetchall()
        )
    else:
        rows = object_sequence(
            conn.execute(
                """
                SELECT id, agent_uuid, turn_key, inbox_id, display_id, item_id, kind, payload,
                       source, created_at, started_at, ended_at, activity_pending, updated_at
                FROM external_agent_work_steps
                WHERE agent_uuid = ?
                ORDER BY id ASC
                """,
                (agent_uuid,),
            ).fetchall()
        )
    return [ExternalWorkStepItem.from_row(row) for row in rows]


def next_status_for_work_steps(current_status: str, steps: Sequence[WorkStepInput]) -> str | None:
    if any(step.activity_pending is True for step in steps):
        return None if current_status == "running" else "running"
    if current_status == "running" and all(
        step.activity_pending is False or step.ended_at is not None for step in steps
    ):
        return "online"
    return None


def resolve_work_step_turn_key(
    turn_key: str | None, inbox_id: int | None, display_id: int | None
) -> str:
    resolved = (turn_key or "").strip() or (
        f"inbox:{inbox_id}"
        if inbox_id is not None
        else (f"display:{display_id}" if display_id is not None else "")
    )
    if not resolved:
        raise ValueError("report_work_steps requires turn_key, inbox_id, or display_id")
    return resolved
