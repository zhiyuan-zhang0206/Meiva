from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypeGuard

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of, object_sequence

from .outbox import append_sync_event


@dataclass(frozen=True, slots=True)
class AgentSummaryInput:
    agent_id: int
    agent_uuid: str
    host: str
    updated_at: str
    name: str | None = None
    status: str | None = "idle"
    model: str | None = None
    harness: str | None = None
    parent_agent_id: int | None = None
    last_message_preview: str | None = None
    last_activity_at: str | None = None
    unread_count: int = 0
    pending_questions: int = 0
    archived: bool = False
    meta_json: str = "{}"

    def to_outbox_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "agent_id": self.agent_id,
            "agent_uuid": self.agent_uuid,
            "host": self.host,
            "name": self.name,
            "model": self.model,
            "harness": self.harness,
            "parent_agent_id": self.parent_agent_id,
            "last_message_preview": self.last_message_preview,
            "last_activity_at": self.last_activity_at,
            "unread_count": self.unread_count,
            "pending_questions": self.pending_questions,
            "archived": int(self.archived),
            "meta_json": self.meta_json,
            "updated_at": self.updated_at,
        }
        if self.status is not None:
            payload["status"] = self.status
        return payload


@dataclass(frozen=True, slots=True)
class ClusterAgentSummary:
    agent_id: int
    agent_uuid: str
    host: str
    name: str | None
    status: str | None
    model: str | None
    harness: str | None
    parent_agent_id: int | None
    last_message_preview: str | None
    last_activity_at: str | None
    unread_count: int
    pending_questions: int
    archived: bool
    meta_json: str
    updated_at: str
    is_local: bool
    host_reachable: bool
    synced_at: str | None

    @property
    def display_to_user(self) -> bool:
        try:
            parsed = object_of(json.loads, self.meta_json)
        except ValueError:
            return True
        if is_object_dict(parsed) and isinstance(parsed.get("display_to_user"), bool):
            return bool(parsed["display_to_user"])
        return True


def upsert_local_agent_summary(
    conn: sqlite3.Connection,
    summary: AgentSummaryInput,
    *,
    compact_outbox_entity: bool = False,
) -> int:
    def _write() -> int:
        _ = conn.execute(
            """
            INSERT INTO local_agent_summary (
                agent_id,
                agent_uuid,
                host,
                name,
                status,
                model,
                harness,
                parent_agent_id,
                last_message_preview,
                last_activity_at,
                unread_count,
                pending_questions,
                archived,
                meta_json,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_id) DO UPDATE SET
                agent_uuid = excluded.agent_uuid,
                host = excluded.host,
                name = excluded.name,
                status = excluded.status,
                model = excluded.model,
                harness = excluded.harness,
                parent_agent_id = excluded.parent_agent_id,
                last_message_preview = excluded.last_message_preview,
                last_activity_at = excluded.last_activity_at,
                unread_count = excluded.unread_count,
                pending_questions = excluded.pending_questions,
                archived = excluded.archived,
                meta_json = excluded.meta_json,
                updated_at = excluded.updated_at
            """,
            (
                summary.agent_id,
                summary.agent_uuid,
                summary.host,
                summary.name,
                summary.status,
                summary.model,
                summary.harness,
                summary.parent_agent_id,
                summary.last_message_preview,
                summary.last_activity_at,
                summary.unread_count,
                summary.pending_questions,
                int(summary.archived),
                summary.meta_json,
                summary.updated_at,
            ),
        )
        return append_sync_event(
            conn,
            kind="agent_summary",
            entity_key=str(summary.agent_id),
            payload=summary.to_outbox_payload(),
            updated_at=summary.updated_at,
            compact_entity=compact_outbox_entity,
        )

    if conn.in_transaction:
        seq = _write()
    else:
        with conn:
            seq = _write()

    return seq


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _cell_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected integer SQLite cell, got {type(value).__name__}")
    return value


def _cell_opt_int(value: object) -> int | None:
    if value is None:
        return None
    return _cell_int(value)


def _cell_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string SQLite cell, got {type(value).__name__}")
    return value


def _cell_opt_str(value: object) -> str | None:
    if value is None:
        return None
    return _cell_str(value)


def read_cluster_agent_summaries(
    conn: sqlite3.Connection, *, include_archived: bool = False
) -> tuple[ClusterAgentSummary, ...]:
    raw_rows = object_sequence(
        conn.execute(
            """
            SELECT
                agent_id,
                agent_uuid,
                host,
                name,
                status,
                model,
                harness,
                parent_agent_id,
                last_message_preview,
                last_activity_at,
                unread_count,
                pending_questions,
                archived,
                meta_json,
                updated_at,
                is_local,
                host_reachable,
                synced_at
            FROM (
                SELECT
                    agent_id,
                    agent_uuid,
                    host,
                    name,
                    status,
                    model,
                    harness,
                    parent_agent_id,
                    last_message_preview,
                    last_activity_at,
                    unread_count,
                    pending_questions,
                    archived,
                    meta_json,
                    updated_at,
                    1 AS is_local,
                    1 AS host_reachable,
                    NULL AS synced_at
                FROM local_agent_summary
                UNION ALL
                SELECT
                    p.agent_id,
                    p.agent_uuid,
                    p.host,
                    p.name,
                    p.status,
                    p.model,
                    p.harness,
                    p.parent_agent_id,
                    p.last_message_preview,
                    p.last_activity_at,
                    p.unread_count,
                    p.pending_questions,
                    p.archived,
                    p.meta_json,
                    p.updated_at,
                    0 AS is_local,
                    COALESCE(c.reachable, 0) AS host_reachable,
                    p.synced_at
                FROM peer_agent_summary_cache AS p
                LEFT JOIN peer_sync_cursors AS c
                    ON p.host = c.peer_host
            )
            WHERE (? = 1 OR archived = 0)
            ORDER BY COALESCE(last_activity_at, updated_at) DESC, agent_id DESC
            """,
            (int(include_archived),),
        ).fetchall()
    )
    summaries: list[ClusterAgentSummary] = []
    for raw_row in raw_rows:
        if not _is_object_tuple(raw_row):
            raise TypeError("expected SQLite row tuple")
        row = raw_row
        summaries.append(
            ClusterAgentSummary(
                agent_id=_cell_int(row[0]),
                agent_uuid=_cell_str(row[1]),
                host=_cell_str(row[2]),
                name=_cell_opt_str(row[3]),
                status=_cell_opt_str(row[4]),
                model=_cell_opt_str(row[5]),
                harness=_cell_opt_str(row[6]),
                parent_agent_id=_cell_opt_int(row[7]),
                last_message_preview=_cell_opt_str(row[8]),
                last_activity_at=_cell_opt_str(row[9]),
                unread_count=_cell_int(row[10]),
                pending_questions=_cell_int(row[11]),
                archived=bool(_cell_int(row[12])),
                meta_json=_cell_str(row[13]),
                updated_at=_cell_str(row[14]),
                is_local=bool(_cell_int(row[15])),
                host_reachable=bool(_cell_int(row[16])),
                synced_at=_cell_opt_str(row[17]),
            )
        )
    return tuple(summaries)


def sync_local_agent_summaries(
    conn: sqlite3.Connection,
    summaries: Sequence[AgentSummaryInput],
) -> int:
    last_seq = 0
    for item in summaries:
        last_seq = upsert_local_agent_summary(conn, item, compact_outbox_entity=True)
    return last_seq


class AmbiguousAgentAliasError(ValueError):
    alias: int
    candidates: tuple[str, ...]

    def __init__(self, alias: int, candidates: Sequence[str]) -> None:
        self.alias = alias
        self.candidates = tuple(sorted(candidates))
        choices = ", ".join(self.candidates)
        super().__init__(
            f"Alias {alias} is ambiguous across multiple agents: {choices}; address by UUID."
        )
