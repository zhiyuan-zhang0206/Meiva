from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal, TypeGuard

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of, object_sequence

SyncKind = Literal[
    "agent_summary",
    "usage_hourly",
    "subscription_balance",
    "cluster_schedule",
    "cluster_schedule_run",
    "attention_span",
    "operator_setting",
    "external_agent",
    "external_inbox",
    "external_reply",
    "external_subscription",
]

MAX_OUTBOX_BATCH_LIMIT: Final[int] = 1000
DEFAULT_OUTBOX_BATCH_LIMIT: Final[int] = 200


@dataclass(frozen=True, slots=True)
class OutboxEvent:
    seq: int
    kind: str
    entity_key: str
    payload_json: str
    updated_at: str

    def payload(self) -> dict[str, object]:
        parsed = object_of(json.loads, self.payload_json)
        if not is_object_dict(parsed):
            raise TypeError("outbox payload must be a JSON object")
        return parsed

    def to_wire(self) -> dict[str, object]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "entity_key": self.entity_key,
            "payload_json": self.payload_json,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_wire(cls, raw: Mapping[str, object]) -> OutboxEvent:
        seq = _req_int(raw, "seq")
        kind = _req_str(raw, "kind")
        entity_key = _req_str(raw, "entity_key")
        payload_json = _req_str(raw, "payload_json")
        updated_at = _req_str(raw, "updated_at")
        return cls(
            seq=seq,
            kind=kind,
            entity_key=entity_key,
            payload_json=payload_json,
            updated_at=updated_at,
        )


@dataclass(frozen=True, slots=True)
class PeerSyncCursor:
    peer_host: str
    last_seq: int
    observed_at: str | None
    reachable: bool


def _req_str(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        raise TypeError(f"expected string for {key!r}")
    return value


def _opt_str(mapping: Mapping[str, object], key: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"expected string or None for {key!r}")
    return value


def _req_int(mapping: Mapping[str, object], key: str) -> int:
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int for {key!r}")
    return value


def _opt_int(mapping: Mapping[str, object], key: str) -> int | None:
    value = mapping.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int or None for {key!r}")
    return value


def _int_default(mapping: Mapping[str, object], key: str, default: int = 0) -> int:
    value = mapping.get(key, default)
    if isinstance(value, bool):
        return int(value)
    if not isinstance(value, int):
        raise TypeError(f"expected int for {key!r}")
    return value


def _float_default(mapping: Mapping[str, object], key: str, default: float = 0.0) -> float:
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"expected float for {key!r}")
    return float(value)


def _json_str_field(mapping: Mapping[str, object], key: str, default: str = "{}") -> str:
    value = mapping.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def append_sync_event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    entity_key: str,
    payload: Mapping[str, object],
    updated_at: str,
    compact_entity: bool = False,
) -> int:
    payload_json = json.dumps(dict(payload), separators=(",", ":"), sort_keys=True)
    if compact_entity:
        _ = conn.execute(
            "DELETE FROM host_sync_outbox WHERE kind = ? AND entity_key = ?",
            (kind, entity_key),
        )
    cursor = conn.execute(
        """
        INSERT INTO host_sync_outbox (kind, entity_key, payload_json, updated_at)
        VALUES (?, ?, ?, ?)
        """,
        (kind, entity_key, payload_json, updated_at),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("host_sync_outbox insert did not return a sequence id")
    return int(cursor.lastrowid)


def compact_outbox(conn: sqlite3.Connection) -> int:
    cursor = conn.execute(
        """
        DELETE FROM host_sync_outbox
        WHERE seq NOT IN (
            SELECT MAX(seq)
            FROM host_sync_outbox
            GROUP BY kind, entity_key
        )
        """
    )
    return max(0, cursor.rowcount)


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _row_tuple(row: object) -> tuple[object, ...]:
    if not _is_object_tuple(row):
        raise TypeError("expected SQLite row tuple")
    return row


def _cell_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected integer SQLite cell, got {type(value).__name__}")
    return value


def _cell_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string SQLite cell, got {type(value).__name__}")
    return value


def _cell_opt_str(value: object) -> str | None:
    if value is None:
        return None
    return _cell_str(value)


def read_outbox_since(
    conn: sqlite3.Connection, *, since_seq: int, limit: int = DEFAULT_OUTBOX_BATCH_LIMIT
) -> tuple[tuple[OutboxEvent, ...], int]:
    clamped_since = max(0, since_seq)
    clamped_limit = max(1, min(limit, MAX_OUTBOX_BATCH_LIMIT))
    rows = object_sequence(
        conn.execute(
            """
            SELECT seq, kind, entity_key, payload_json, updated_at
            FROM host_sync_outbox
            WHERE seq > ?
            ORDER BY seq ASC
            LIMIT ?
            """,
            (clamped_since, clamped_limit),
        ).fetchall()
    )
    events: list[OutboxEvent] = []
    for raw_row in rows:
        row = _row_tuple(raw_row)
        events.append(
            OutboxEvent(
                seq=_cell_int(row[0]),
                kind=_cell_str(row[1]),
                entity_key=_cell_str(row[2]),
                payload_json=_cell_str(row[3]),
                updated_at=_cell_str(row[4]),
            )
        )
    head_raw = object_of(
        conn.execute("SELECT COALESCE(MAX(seq), 0) FROM host_sync_outbox").fetchone
    )
    head_seq = _cell_int(_row_tuple(head_raw)[0]) if head_raw is not None else 0
    return tuple(events), head_seq


def read_peer_cursor(conn: sqlite3.Connection, peer_host: str) -> PeerSyncCursor:
    raw = object_of(
        conn.execute(
            """
            SELECT peer_host, last_seq, observed_at, reachable
            FROM peer_sync_cursors
            WHERE peer_host = ?
            """,
            (peer_host,),
        ).fetchone
    )
    if raw is None:
        return PeerSyncCursor(peer_host=peer_host, last_seq=0, observed_at=None, reachable=False)
    row = _row_tuple(raw)
    return PeerSyncCursor(
        peer_host=_cell_str(row[0]),
        last_seq=_cell_int(row[1]),
        observed_at=_cell_opt_str(row[2]),
        reachable=bool(_cell_int(row[3])),
    )


def read_all_peer_cursors(conn: sqlite3.Connection) -> dict[str, PeerSyncCursor]:
    rows = object_sequence(
        conn.execute(
            "SELECT peer_host, last_seq, observed_at, reachable FROM peer_sync_cursors"
        ).fetchall()
    )
    cursors: dict[str, PeerSyncCursor] = {}
    for raw_row in rows:
        row = _row_tuple(raw_row)
        host = _cell_str(row[0])
        cursors[host] = PeerSyncCursor(
            peer_host=host,
            last_seq=_cell_int(row[1]),
            observed_at=_cell_opt_str(row[2]),
            reachable=bool(_cell_int(row[3])),
        )
    return cursors


def mark_peer_unreachable(conn: sqlite3.Connection, *, peer_host: str, observed_at: str) -> None:
    _ = conn.execute(
        """
        INSERT INTO peer_sync_cursors (peer_host, last_seq, observed_at, reachable)
        VALUES (?, 0, ?, 0)
        ON CONFLICT(peer_host) DO UPDATE SET
            observed_at = excluded.observed_at,
            reachable = 0
        """,
        (peer_host, observed_at),
    )


def _apply_agent_summary(
    conn: sqlite3.Connection,
    *,
    peer_host: str,
    payload: Mapping[str, object],
    updated_at: str,
    observed_at: str,
) -> None:
    host = _opt_str(payload, "host") or peer_host
    effective_updated_at = _opt_str(payload, "updated_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO peer_agent_summary_cache (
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
            synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            updated_at = excluded.updated_at,
            synced_at = excluded.synced_at
        WHERE excluded.updated_at >= peer_agent_summary_cache.updated_at
        """,
        (
            _req_int(payload, "agent_id"),
            _req_str(payload, "agent_uuid"),
            host,
            _opt_str(payload, "name"),
            _opt_str(payload, "status") or "idle",
            _opt_str(payload, "model"),
            _opt_str(payload, "harness"),
            _opt_int(payload, "parent_agent_id"),
            _opt_str(payload, "last_message_preview"),
            _opt_str(payload, "last_activity_at"),
            _int_default(payload, "unread_count", 0),
            _int_default(payload, "pending_questions", 0),
            _int_default(payload, "archived", 0),
            _json_str_field(payload, "meta_json", "{}"),
            effective_updated_at,
            observed_at,
        ),
    )


def _apply_usage_hourly(
    conn: sqlite3.Connection,
    *,
    peer_host: str,
    payload: Mapping[str, object],
    updated_at: str,
    observed_at: str,
) -> None:
    host = _opt_str(payload, "host") or peer_host
    effective_updated_at = _opt_str(payload, "updated_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO peer_usage_hourly_cache (
            host,
            hour_utc,
            provider,
            model,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            cost_usd,
            request_count,
            updated_at,
            synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(host, hour_utc, provider, model) DO UPDATE SET
            input_tokens = excluded.input_tokens,
            output_tokens = excluded.output_tokens,
            cache_read_tokens = excluded.cache_read_tokens,
            cache_write_tokens = excluded.cache_write_tokens,
            cost_usd = excluded.cost_usd,
            request_count = excluded.request_count,
            updated_at = excluded.updated_at,
            synced_at = excluded.synced_at
        WHERE excluded.updated_at >= peer_usage_hourly_cache.updated_at
        """,
        (
            host,
            _req_str(payload, "hour_utc"),
            _req_str(payload, "provider"),
            _req_str(payload, "model"),
            _int_default(payload, "input_tokens", 0),
            _int_default(payload, "output_tokens", 0),
            _int_default(payload, "cache_read_tokens", 0),
            _int_default(payload, "cache_write_tokens", 0),
            _float_default(payload, "cost_usd", 0.0),
            _int_default(payload, "request_count", 0),
            effective_updated_at,
            observed_at,
        ),
    )


def _apply_subscription_balance(
    conn: sqlite3.Connection,
    *,
    peer_host: str,
    payload: Mapping[str, object],
    updated_at: str,
) -> None:
    source_host = _opt_str(payload, "source_host") or peer_host
    observed_at = _opt_str(payload, "observed_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO subscription_balances (
            provider, account, source_host, observed_at, expires_at, windows_json
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(provider, account) DO UPDATE SET
            source_host = excluded.source_host,
            observed_at = excluded.observed_at,
            expires_at = excluded.expires_at,
            windows_json = excluded.windows_json
        WHERE excluded.observed_at >= subscription_balances.observed_at
        """,
        (
            _req_str(payload, "provider"),
            _req_str(payload, "account"),
            source_host,
            observed_at,
            _opt_str(payload, "expires_at"),
            _json_str_field(payload, "windows_json", "[]"),
        ),
    )


def _apply_cluster_schedule(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    effective_updated_at = _opt_str(payload, "updated_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO cluster_schedules (
            schedule_id,
            name,
            enabled,
            cron_expr,
            interval_seconds,
            run_at,
            timezone,
            required_capability,
            payload_json,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(schedule_id) DO UPDATE SET
            name = excluded.name,
            enabled = excluded.enabled,
            cron_expr = excluded.cron_expr,
            interval_seconds = excluded.interval_seconds,
            run_at = excluded.run_at,
            timezone = excluded.timezone,
            required_capability = excluded.required_capability,
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        WHERE excluded.updated_at >= cluster_schedules.updated_at
        """,
        (
            _req_str(payload, "schedule_id"),
            _req_str(payload, "name"),
            _int_default(payload, "enabled", 1),
            _opt_str(payload, "cron_expr"),
            _opt_int(payload, "interval_seconds"),
            _opt_str(payload, "run_at"),
            _opt_str(payload, "timezone") or "UTC",
            _opt_str(payload, "required_capability"),
            _json_str_field(payload, "payload_json", "{}"),
            effective_updated_at,
        ),
    )


def _apply_cluster_schedule_run(
    conn: sqlite3.Connection,
    *,
    peer_host: str,
    payload: Mapping[str, object],
    updated_at: str,
) -> None:
    effective_updated_at = _opt_str(payload, "updated_at") or updated_at
    executor_host = _opt_str(payload, "executor_host") or peer_host
    _ = conn.execute(
        """
        INSERT INTO cluster_schedule_runs (
            schedule_id,
            fire_slot,
            executor_host,
            status,
            started_at,
            finished_at,
            result_json,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(schedule_id, fire_slot) DO UPDATE SET
            executor_host = excluded.executor_host,
            status = excluded.status,
            started_at = excluded.started_at,
            finished_at = excluded.finished_at,
            result_json = excluded.result_json,
            updated_at = excluded.updated_at
        WHERE excluded.updated_at >= cluster_schedule_runs.updated_at
        """,
        (
            _req_str(payload, "schedule_id"),
            _req_str(payload, "fire_slot"),
            executor_host,
            _req_str(payload, "status"),
            _req_str(payload, "started_at"),
            _opt_str(payload, "finished_at"),
            _json_str_field(payload, "result_json", "{}"),
            effective_updated_at,
        ),
    )


def _apply_attention_span(
    conn: sqlite3.Connection,
    *,
    peer_host: str,
    payload: Mapping[str, object],
    updated_at: str,
) -> None:
    source_host = _opt_str(payload, "source_host") or peer_host
    effective_updated_at = _opt_str(payload, "updated_at") or updated_at
    _ = conn.execute(
        """
        INSERT OR IGNORE INTO operator_attention_spans (
            span_id, source_host, client_id, agent_id, started_at, ended_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _req_str(payload, "span_id"),
            source_host,
            _req_str(payload, "client_id"),
            _opt_int(payload, "agent_id"),
            _req_str(payload, "started_at"),
            _req_str(payload, "ended_at"),
            effective_updated_at,
        ),
    )


def _apply_operator_setting(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    effective_updated_at = _opt_str(payload, "updated_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO operator_settings (key, value_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value_json = excluded.value_json,
            updated_at = excluded.updated_at
        WHERE excluded.updated_at >= operator_settings.updated_at
        """,
        (
            _req_str(payload, "key"),
            _json_str_field(payload, "value_json", "null"),
            effective_updated_at,
        ),
    )


def _apply_external_agent(
    conn: sqlite3.Connection, *, peer_host: str, payload: Mapping[str, object], updated_at: str
) -> None:
    last_seen = _opt_str(payload, "last_seen_at") or updated_at
    created_at = _opt_str(payload, "created_at") or updated_at
    _ = conn.execute(
        """
        INSERT INTO external_agents (
            alias, uuid, client_name, label, harness, connected_host, status, last_seen_at, created_at, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(uuid) DO UPDATE SET
            label = excluded.label,
            harness = excluded.harness,
            connected_host = excluded.connected_host,
            status = excluded.status,
            last_seen_at = excluded.last_seen_at,
            metadata_json = excluded.metadata_json
        WHERE excluded.last_seen_at >= external_agents.last_seen_at
        """,
        (
            _req_int(payload, "alias"),
            _req_str(payload, "uuid"),
            _req_str(payload, "client_name"),
            _req_str(payload, "label"),
            _req_str(payload, "harness"),
            _opt_str(payload, "connected_host") or peer_host,
            _opt_str(payload, "status") or "online",
            last_seen,
            created_at,
            _json_str_field(payload, "metadata_json", "{}"),
        ),
    )


def _apply_external_inbox(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    _ = conn.execute(
        """
        INSERT INTO external_agent_inbox (
            agent_uuid, from_principal, from_alias, content, operation_key, created_at, acked_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(agent_uuid, operation_key) DO UPDATE SET
            acked_at = COALESCE(excluded.acked_at, external_agent_inbox.acked_at)
        """,
        (
            _req_str(payload, "agent_uuid"),
            _req_str(payload, "from_principal"),
            _opt_int(payload, "from_alias"),
            _req_str(payload, "content"),
            _req_str(payload, "operation_key"),
            _opt_str(payload, "created_at") or updated_at,
            _opt_str(payload, "acked_at"),
        ),
    )


def _apply_external_reply(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    _ = conn.execute(
        """
        INSERT INTO external_agent_replies (
            agent_uuid, inbox_id, content, reply_key, created_at, suggestions_json, read_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(reply_key) DO UPDATE SET
            read_at = COALESCE(excluded.read_at, external_agent_replies.read_at)
        """,
        (
            _req_str(payload, "agent_uuid"),
            _opt_int(payload, "inbox_id"),
            _req_str(payload, "content"),
            _req_str(payload, "reply_key"),
            _opt_str(payload, "created_at") or updated_at,
            _json_str_field(payload, "suggestions_json", "[]"),
            _opt_str(payload, "read_at"),
        ),
    )


def _apply_external_subscription(
    conn: sqlite3.Connection, *, payload: Mapping[str, object], updated_at: str
) -> None:
    if _int_default(payload, "deleted", 0):
        _ = conn.execute(
            "DELETE FROM external_event_subscriptions WHERE id = ?",
            (_req_str(payload, "id"),),
        )
        return
    _ = conn.execute(
        """
        INSERT INTO external_event_subscriptions (
            id, agent_uuid, event_types_json, delivery_mode, webhook_url, hmac_secret, created_at, last_cursor
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            event_types_json = excluded.event_types_json,
            delivery_mode = excluded.delivery_mode,
            webhook_url = excluded.webhook_url,
            hmac_secret = excluded.hmac_secret,
            last_cursor = MAX(external_event_subscriptions.last_cursor, excluded.last_cursor)
        """,
        (
            _req_str(payload, "id"),
            _req_str(payload, "agent_uuid"),
            _json_str_field(payload, "event_types_json", "[]"),
            _req_str(payload, "delivery_mode"),
            _opt_str(payload, "webhook_url"),
            _opt_str(payload, "hmac_secret"),
            _opt_str(payload, "created_at") or updated_at,
            _int_default(payload, "last_cursor", 0),
        ),
    )


def apply_peer_sync_batch(
    conn: sqlite3.Connection,
    *,
    peer_host: str,
    events: Sequence[OutboxEvent],
    latest_seq: int,
    observed_at: str,
) -> int:
    applied = 0
    max_seq = max(0, latest_seq)
    for event in events:
        max_seq = max(max_seq, event.seq)
        payload = event.payload()
        if event.kind == "agent_summary":
            _apply_agent_summary(
                conn,
                peer_host=peer_host,
                payload=payload,
                updated_at=event.updated_at,
                observed_at=observed_at,
            )
        elif event.kind == "usage_hourly":
            _apply_usage_hourly(
                conn,
                peer_host=peer_host,
                payload=payload,
                updated_at=event.updated_at,
                observed_at=observed_at,
            )
        elif event.kind == "subscription_balance":
            _apply_subscription_balance(
                conn, peer_host=peer_host, payload=payload, updated_at=event.updated_at
            )
        elif event.kind == "cluster_schedule":
            _apply_cluster_schedule(conn, payload=payload, updated_at=event.updated_at)
        elif event.kind == "cluster_schedule_run":
            _apply_cluster_schedule_run(
                conn, peer_host=peer_host, payload=payload, updated_at=event.updated_at
            )
        elif event.kind == "attention_span":
            _apply_attention_span(
                conn, peer_host=peer_host, payload=payload, updated_at=event.updated_at
            )
        elif event.kind == "operator_setting":
            _apply_operator_setting(conn, payload=payload, updated_at=event.updated_at)
        elif event.kind == "external_agent":
            _apply_external_agent(
                conn, peer_host=peer_host, payload=payload, updated_at=event.updated_at
            )
        elif event.kind == "external_inbox":
            _apply_external_inbox(conn, payload=payload, updated_at=event.updated_at)
        elif event.kind == "external_reply":
            _apply_external_reply(conn, payload=payload, updated_at=event.updated_at)
        elif event.kind == "external_subscription":
            _apply_external_subscription(conn, payload=payload, updated_at=event.updated_at)
        else:
            continue
        applied += 1

    _ = conn.execute(
        """
        INSERT INTO peer_sync_cursors (peer_host, last_seq, observed_at, reachable)
        VALUES (?, ?, ?, 1)
        ON CONFLICT(peer_host) DO UPDATE SET
            last_seq = MAX(peer_sync_cursors.last_seq, excluded.last_seq),
            observed_at = excluded.observed_at,
            reachable = 1
        """,
        (peer_host, max_seq, observed_at),
    )
    return applied
