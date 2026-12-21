"""Read an Agent's committed `assistant_message` history from Timeline v4."""

from __future__ import annotations

from datetime import datetime
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import TypedDict
from uuid import UUID

from base.api_contracts.conversation.timeline_v4 import TimelineBodyState, TimelineItemMeta
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_payload_visibility
from meiva_meta_harness.domain.to_user.delivery.read_state import read_state


class HistoryEntry(TypedDict):
    publication_id: str
    created_at: str
    content: str | None
    reply_unavailable: bool
    seen: bool


class HistoryUnavailableError(RuntimeError): ...


def read_history(
    writes: HostLocalWrites,
    agent: UUID,
    *,
    after_id: int,
    limit: int,
) -> list[HistoryEntry]:
    try:
        with writes.local_history_snapshot(agent) as (conn, _):
            return _read_rows(conn, after_id=after_id, limit=limit)
    except (OSError, SQLiteError, ValueError) as exc:
        raise HistoryUnavailableError("agent history is unavailable") from exc


def _read_rows(conn: Connection, *, after_id: int, limit: int) -> list[HistoryEntry]:
    seen = read_state(conn).seen_seq
    entries: list[HistoryEntry] = []
    cursor = after_id
    batch_size = max(limit, 64)
    while len(entries) < limit:
        rows = object_sequence(
            conn.execute(
                """
                SELECT seq, created_at, source, payload, body_state, meta_json
                FROM timeline_items
                WHERE kind = 'assistant_message' AND seq > ?
                ORDER BY seq ASC LIMIT ?
                """,
                (cursor, batch_size),
            ).fetchall()
        )
        if not rows:
            break
        for row in rows:
            match row:
                case (
                    int() as seq,
                    str() as created_at,
                    (str() | None) as source,
                    str() as payload,
                    str() as body_state,
                    str() as meta_json,
                ):
                    cursor = seq
                    _ = datetime.fromisoformat(created_at)
                    meta = TimelineItemMeta.model_validate_json(meta_json)
                    unavailable = body_state == TimelineBodyState.UNAVAILABLE.value
                    vis = evaluate_assistant_payload_visibility(
                        payload,
                        reply_mode=meta.reply_mode,
                        non_human_wake=bool(meta.non_human_wake),
                        explicit_visibility=bool(meta.explicit_visibility),
                        source=source,
                    )
                    if not (vis.user_facing or unavailable):
                        continue
                    entries.append(
                        {
                            "publication_id": str(seq),
                            "created_at": created_at,
                            "content": None if unavailable else vis.display_text,
                            "reply_unavailable": unavailable,
                            "seen": seq <= seen,
                        }
                    )
                    if len(entries) >= limit:
                        break
                case _:
                    raise ValueError("Malformed timeline assistant_message row")
        if len(rows) < batch_size:
            break
    return entries
