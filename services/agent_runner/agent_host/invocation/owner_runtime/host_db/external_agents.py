from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeGuard

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of, object_sequence

from .outbox import append_sync_event


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _row(raw: object) -> tuple[object, ...]:
    if not _is_row_tuple(raw):
        raise TypeError("expected sqlite row tuple")
    return raw


def _cell_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected integer column, got {type(value).__name__}")
    return value


def _cell_opt_int(value: object) -> int | None:
    if value is None:
        return None
    return _cell_int(value)


def _cell_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string column, got {type(value).__name__}")
    return value


def _cell_opt_str(value: object) -> str | None:
    if value is None:
        return None
    return _cell_str(value)


def _cell_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"expected float column, got {type(value).__name__}")
    return float(value)


def _decode_str_tuple(raw: str) -> tuple[str, ...]:
    parsed = object_of(json.loads, raw)
    if not is_object_list(parsed):
        raise TypeError("expected JSON array of strings")
    items: list[str] = []
    for item in parsed:
        items.append(_cell_str(item))
    return tuple(items)


def _decode_meta(raw: str) -> dict[str, object]:
    parsed = object_of(json.loads, raw)
    if not is_object_dict(parsed):
        return {}
    return dict(parsed)


@dataclass(frozen=True, slots=True)
class ExternalAgentRecord:
    alias: int
    uuid: str
    client_name: str
    label: str
    harness: str
    connected_host: str
    status: str
    last_seen_at: str
    created_at: str
    metadata: dict[str, object]

    @classmethod
    def from_row(cls, raw_row: object) -> ExternalAgentRecord:
        row = _row(raw_row)
        return cls(
            alias=_cell_int(row[0]),
            uuid=_cell_str(row[1]),
            client_name=_cell_str(row[2]),
            label=_cell_str(row[3]),
            harness=_cell_str(row[4]),
            connected_host=_cell_str(row[5]),
            status=_cell_str(row[6]),
            last_seen_at=_cell_str(row[7]),
            created_at=_cell_str(row[8]),
            metadata=_decode_meta(_cell_str(row[9])),
        )


@dataclass(frozen=True, slots=True)
class ExternalInboxItem:
    id: int
    agent_uuid: str
    from_principal: str
    from_alias: int | None
    content: str
    operation_key: str
    created_at: str
    acked_at: str | None

    @classmethod
    def from_row(cls, raw_row: object) -> ExternalInboxItem:
        row = _row(raw_row)
        return cls(
            id=_cell_int(row[0]),
            agent_uuid=_cell_str(row[1]),
            from_principal=_cell_str(row[2]),
            from_alias=_cell_opt_int(row[3]),
            content=_cell_str(row[4]),
            operation_key=_cell_str(row[5]),
            created_at=_cell_str(row[6]),
            acked_at=_cell_opt_str(row[7]),
        )


@dataclass(frozen=True, slots=True)
class ExternalReplyItem:
    id: int
    agent_uuid: str
    inbox_id: int | None
    content: str
    reply_key: str
    created_at: str

    @classmethod
    def from_row(cls, raw_row: object) -> ExternalReplyItem:
        row = _row(raw_row)
        return cls(
            id=_cell_int(row[0]),
            agent_uuid=_cell_str(row[1]),
            inbox_id=_cell_opt_int(row[2]),
            content=_cell_str(row[3]),
            reply_key=_cell_str(row[4]),
            created_at=_cell_str(row[5]),
        )


@dataclass(frozen=True, slots=True)
class ExternalSubscription:
    id: str
    agent_uuid: str
    event_types: tuple[str, ...]
    delivery_mode: str
    webhook_url: str | None
    hmac_secret: str | None
    created_at: str
    last_cursor: int

    @classmethod
    def from_row(cls, raw_row: object) -> ExternalSubscription:
        row = _row(raw_row)
        return cls(
            id=_cell_str(row[0]),
            agent_uuid=_cell_str(row[1]),
            event_types=_decode_str_tuple(_cell_str(row[2])),
            delivery_mode=_cell_str(row[3]),
            webhook_url=_cell_opt_str(row[4]),
            hmac_secret=_cell_opt_str(row[5]),
            created_at=_cell_str(row[6]),
            last_cursor=_cell_int(row[7]),
        )


@dataclass(frozen=True, slots=True)
class OAuthClientRecord:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    created_at: str


class ExternalAgentStore:
    def claim_identity(
        self,
        conn: sqlite3.Connection,
        *,
        client_name: str,
        label: str | None,
        harness: str,
        connected_host: str,
        now: str,
        allocate_uuid: Callable[[], str],
        min_alias: int = 9000,
    ) -> ExternalAgentRecord:
        existing = self.get_by_client_name(conn, client_name)
        chosen_label = (label or client_name).strip() or client_name
        if existing is not None:
            _ = conn.execute(
                """
                UPDATE external_agents
                SET label = ?, harness = ?, connected_host = ?, status = 'online', last_seen_at = ?
                WHERE uuid = ?
                """,
                (chosen_label, harness, connected_host, now, existing.uuid),
            )
            updated = self.get_by_uuid(conn, existing.uuid)
            if updated is None:
                raise RuntimeError("External agent disappeared after update")
            self._emit_agent_outbox(conn, updated, now=now)
            return updated

        max_ext_raw = object_of(
            conn.execute("SELECT COALESCE(MAX(alias), 0) FROM external_agents").fetchone
        )
        max_host_raw = object_of(
            conn.execute("SELECT COALESCE(MAX(agent_id), 0) FROM host_agents").fetchone
        )
        max_ext = _cell_int(_row(max_ext_raw)[0]) if max_ext_raw is not None else 0
        max_host = _cell_int(_row(max_host_raw)[0]) if max_host_raw is not None else 0
        next_alias = max(min_alias, max_ext + 1, max_host + 1)
        agent_uuid = allocate_uuid()
        _ = conn.execute(
            """
            INSERT INTO external_agents (
                alias, uuid, client_name, label, harness, connected_host, status, last_seen_at, created_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, 'online', ?, ?, '{}')
            """,
            (next_alias, agent_uuid, client_name, chosen_label, harness, connected_host, now, now),
        )
        created = self.get_by_uuid(conn, agent_uuid)
        if created is None:
            raise RuntimeError("External agent failed to persist")
        self._emit_agent_outbox(conn, created, now=now)
        return created

    def _emit_agent_outbox(
        self, conn: sqlite3.Connection, record: ExternalAgentRecord, *, now: str
    ) -> None:
        _ = append_sync_event(
            conn,
            kind="external_agent",
            entity_key=record.uuid,
            payload={
                "alias": record.alias,
                "uuid": record.uuid,
                "client_name": record.client_name,
                "label": record.label,
                "harness": record.harness,
                "connected_host": record.connected_host,
                "status": record.status,
                "last_seen_at": record.last_seen_at,
                "created_at": record.created_at,
                "metadata_json": json.dumps(record.metadata, separators=(",", ":")),
            },
            updated_at=now,
            compact_entity=True,
        )

    def get_by_alias(self, conn: sqlite3.Connection, alias: int) -> ExternalAgentRecord | None:
        raw = object_of(
            conn.execute(
                """
                SELECT alias, uuid, client_name, label, harness, connected_host,
                       status, last_seen_at, created_at, metadata_json
                FROM external_agents WHERE alias = ?
                """,
                (alias,),
            ).fetchone
        )
        return None if raw is None else ExternalAgentRecord.from_row(raw)

    def get_by_uuid(self, conn: sqlite3.Connection, agent_uuid: str) -> ExternalAgentRecord | None:
        raw = object_of(
            conn.execute(
                """
                SELECT alias, uuid, client_name, label, harness, connected_host,
                       status, last_seen_at, created_at, metadata_json
                FROM external_agents WHERE uuid = ?
                """,
                (agent_uuid,),
            ).fetchone
        )
        return None if raw is None else ExternalAgentRecord.from_row(raw)

    def get_by_client_name(
        self, conn: sqlite3.Connection, client_name: str
    ) -> ExternalAgentRecord | None:
        raw = object_of(
            conn.execute(
                """
                SELECT alias, uuid, client_name, label, harness, connected_host,
                       status, last_seen_at, created_at, metadata_json
                FROM external_agents WHERE client_name = ?
                """,
                (client_name,),
            ).fetchone
        )
        return None if raw is None else ExternalAgentRecord.from_row(raw)

    def list_agents(self, conn: sqlite3.Connection) -> tuple[ExternalAgentRecord, ...]:
        rows = object_sequence(
            conn.execute(
                """
                SELECT alias, uuid, client_name, label, harness, connected_host,
                       status, last_seen_at, created_at, metadata_json
                FROM external_agents ORDER BY alias ASC
                """
            ).fetchall()
        )
        return tuple(ExternalAgentRecord.from_row(row) for row in rows)

    def enqueue_inbox(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        from_principal: str,
        from_alias: int | None,
        content: str,
        operation_key: str,
        now: str,
    ) -> tuple[ExternalInboxItem, bool]:
        existing_raw = object_of(
            conn.execute(
                """
                SELECT id, agent_uuid, from_principal, from_alias, content,
                       operation_key, created_at, acked_at
                FROM external_agent_inbox WHERE agent_uuid = ? AND operation_key = ?
                """,
                (agent_uuid, operation_key),
            ).fetchone
        )
        if existing_raw is not None:
            return ExternalInboxItem.from_row(existing_raw), False
        cursor = conn.execute(
            """
            INSERT INTO external_agent_inbox (
                agent_uuid, from_principal, from_alias, content, operation_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (agent_uuid, from_principal, from_alias, content, operation_key, now),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("Failed to insert external_agent_inbox row")
        _ = append_sync_event(
            conn,
            kind="external_inbox",
            entity_key=f"{agent_uuid}:{operation_key}",
            payload={
                "agent_uuid": agent_uuid,
                "from_principal": from_principal,
                "from_alias": from_alias,
                "content": content,
                "operation_key": operation_key,
                "created_at": now,
                "acked_at": None,
            },
            updated_at=now,
            compact_entity=False,
        )
        created_raw = object_of(
            conn.execute(
                """
                SELECT id, agent_uuid, from_principal, from_alias, content,
                       operation_key, created_at, acked_at
                FROM external_agent_inbox WHERE id = ?
                """,
                (int(cursor.lastrowid),),
            ).fetchone
        )
        return ExternalInboxItem.from_row(created_raw), True

    def read_inbox(
        self,
        conn: sqlite3.Connection,
        agent_uuid: str,
        *,
        unread_only: bool = True,
        after_id: int = 0,
        limit: int = 50,
    ) -> tuple[ExternalInboxItem, ...]:
        clamped_limit = max(1, min(limit, 500))
        if unread_only:
            sql = """
                SELECT id, agent_uuid, from_principal, from_alias, content,
                       operation_key, created_at, acked_at
                FROM external_agent_inbox
                WHERE agent_uuid = ? AND id > ? AND acked_at IS NULL
                ORDER BY id ASC LIMIT ?
            """
        else:
            sql = """
                SELECT id, agent_uuid, from_principal, from_alias, content,
                       operation_key, created_at, acked_at
                FROM external_agent_inbox
                WHERE agent_uuid = ? AND id > ?
                ORDER BY id ASC LIMIT ?
            """
        rows = object_sequence(
            conn.execute(sql, (agent_uuid, max(0, after_id), clamped_limit)).fetchall()
        )
        return tuple(ExternalInboxItem.from_row(row) for row in rows)

    def ack_inbox(
        self, conn: sqlite3.Connection, agent_uuid: str, inbox_ids: Sequence[int], *, now: str
    ) -> int:
        if not inbox_ids:
            return 0
        acked = 0
        for item_id in dict.fromkeys(inbox_ids):
            cursor = conn.execute(
                """
                UPDATE external_agent_inbox SET acked_at = ?
                WHERE id = ? AND agent_uuid = ? AND acked_at IS NULL
                """,
                (now, item_id, agent_uuid),
            )
            if cursor.rowcount > 0:
                acked += 1
                raw = object_of(
                    conn.execute(
                        """
                        SELECT id, agent_uuid, from_principal, from_alias, content,
                               operation_key, created_at, acked_at
                        FROM external_agent_inbox WHERE id = ?
                        """,
                        (item_id,),
                    ).fetchone
                )
                if raw is not None:
                    item = ExternalInboxItem.from_row(raw)
                    _ = append_sync_event(
                        conn,
                        kind="external_inbox",
                        entity_key=f"{item.agent_uuid}:{item.operation_key}",
                        payload={
                            "agent_uuid": item.agent_uuid,
                            "from_principal": item.from_principal,
                            "from_alias": item.from_alias,
                            "content": item.content,
                            "operation_key": item.operation_key,
                            "created_at": item.created_at,
                            "acked_at": item.acked_at,
                        },
                        updated_at=now,
                        compact_entity=False,
                    )
        return acked

    def post_reply(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        inbox_id: int | None,
        content: str,
        reply_key: str,
        now: str,
    ) -> ExternalReplyItem:
        existing_raw = object_of(
            conn.execute(
                """
                SELECT id, agent_uuid, inbox_id, content, reply_key, created_at
                FROM external_agent_replies WHERE reply_key = ?
                """,
                (reply_key,),
            ).fetchone
        )
        if existing_raw is not None:
            return ExternalReplyItem.from_row(existing_raw)
        cursor = conn.execute(
            """
            INSERT INTO external_agent_replies (agent_uuid, inbox_id, content, reply_key, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (agent_uuid, inbox_id, content, reply_key, now),
        )
        _ = append_sync_event(
            conn,
            kind="external_reply",
            entity_key=reply_key,
            payload={
                "agent_uuid": agent_uuid,
                "inbox_id": inbox_id,
                "content": content,
                "reply_key": reply_key,
                "created_at": now,
            },
            updated_at=now,
            compact_entity=False,
        )
        raw = object_of(
            conn.execute(
                """
                SELECT id, agent_uuid, inbox_id, content, reply_key, created_at
                FROM external_agent_replies WHERE id = ?
                """,
                (int(cursor.lastrowid or 0),),
            ).fetchone
        )
        return ExternalReplyItem.from_row(raw)

    def read_latest_reply(
        self, conn: sqlite3.Connection, agent_uuid: str
    ) -> ExternalReplyItem | None:
        raw = object_of(
            conn.execute(
                """
                SELECT id, agent_uuid, inbox_id, content, reply_key, created_at
                FROM external_agent_replies WHERE agent_uuid = ? ORDER BY id DESC LIMIT 1
                """,
                (agent_uuid,),
            ).fetchone
        )
        return None if raw is None else ExternalReplyItem.from_row(raw)

    def create_subscription(
        self,
        conn: sqlite3.Connection,
        *,
        subscription_id: str,
        agent_uuid: str,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
        now: str,
    ) -> ExternalSubscription:
        types_json = json.dumps(list(event_types), separators=(",", ":"))
        _ = conn.execute(
            """
            INSERT OR REPLACE INTO external_event_subscriptions (
                id, agent_uuid, event_types_json, delivery_mode, webhook_url, hmac_secret, created_at, last_cursor
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (subscription_id, agent_uuid, types_json, delivery_mode, webhook_url, hmac_secret, now),
        )
        _ = append_sync_event(
            conn,
            kind="external_subscription",
            entity_key=subscription_id,
            payload={
                "id": subscription_id,
                "agent_uuid": agent_uuid,
                "event_types_json": types_json,
                "delivery_mode": delivery_mode,
                "webhook_url": webhook_url,
                "hmac_secret": hmac_secret,
                "created_at": now,
                "last_cursor": 0,
            },
            updated_at=now,
            compact_entity=True,
        )
        return ExternalSubscription(
            id=subscription_id,
            agent_uuid=agent_uuid,
            event_types=event_types,
            delivery_mode=delivery_mode,
            webhook_url=webhook_url,
            hmac_secret=hmac_secret,
            created_at=now,
            last_cursor=0,
        )

    def list_subscriptions(
        self, conn: sqlite3.Connection, *, agent_uuid: str | None = None
    ) -> tuple[ExternalSubscription, ...]:
        if agent_uuid is None:
            rows = object_sequence(
                conn.execute(
                    """
                    SELECT id, agent_uuid, event_types_json, delivery_mode,
                           webhook_url, hmac_secret, created_at, last_cursor
                    FROM external_event_subscriptions ORDER BY created_at ASC
                    """
                ).fetchall()
            )
        else:
            rows = object_sequence(
                conn.execute(
                    """
                    SELECT id, agent_uuid, event_types_json, delivery_mode,
                           webhook_url, hmac_secret, created_at, last_cursor
                    FROM external_event_subscriptions WHERE agent_uuid = ? ORDER BY created_at ASC
                    """,
                    (agent_uuid,),
                ).fetchall()
            )
        return tuple(ExternalSubscription.from_row(row) for row in rows)

    def delete_subscription(
        self, conn: sqlite3.Connection, subscription_id: str, *, now: str
    ) -> bool:
        cursor = conn.execute(
            "DELETE FROM external_event_subscriptions WHERE id = ?",
            (subscription_id,),
        )
        if cursor.rowcount <= 0:
            return False
        _ = append_sync_event(
            conn,
            kind="external_subscription",
            entity_key=subscription_id,
            payload={"id": subscription_id, "deleted": 1},
            updated_at=now,
            compact_entity=True,
        )
        return True

    def advance_subscription_cursor(
        self, conn: sqlite3.Connection, subscription_id: str, cursor_val: int
    ) -> None:
        _ = conn.execute(
            """
            UPDATE external_event_subscriptions
            SET last_cursor = MAX(last_cursor, ?)
            WHERE id = ?
            """,
            (cursor_val, subscription_id),
        )

    def register_oauth_client(
        self,
        conn: sqlite3.Connection,
        *,
        client_id: str,
        client_name: str,
        redirect_uris: tuple[str, ...],
        now: str,
    ) -> OAuthClientRecord:
        uris_json = json.dumps(list(redirect_uris), separators=(",", ":"))
        _ = conn.execute(
            """
            INSERT INTO mcp_oauth_clients (client_id, client_name, redirect_uris_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (client_id, client_name, uris_json, now),
        )
        return OAuthClientRecord(
            client_id=client_id,
            client_name=client_name,
            redirect_uris=redirect_uris,
            created_at=now,
        )

    def get_oauth_client(
        self, conn: sqlite3.Connection, client_id: str
    ) -> OAuthClientRecord | None:
        raw = object_of(
            conn.execute(
                "SELECT client_id, client_name, redirect_uris_json, created_at FROM mcp_oauth_clients WHERE client_id = ?",
                (client_id,),
            ).fetchone
        )
        if raw is None:
            return None
        row = _row(raw)
        return OAuthClientRecord(
            client_id=_cell_str(row[0]),
            client_name=_cell_str(row[1]),
            redirect_uris=_decode_str_tuple(_cell_str(row[2])),
            created_at=_cell_str(row[3]),
        )

    def issue_auth_code(
        self,
        conn: sqlite3.Connection,
        *,
        code_hash: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
        expires_at: float,
    ) -> None:
        _ = conn.execute(
            """
            INSERT INTO mcp_oauth_codes (
                code_hash, client_id, redirect_uri, code_challenge, code_challenge_method, scope, expires_at, used
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                code_hash,
                client_id,
                redirect_uri,
                code_challenge,
                code_challenge_method,
                scope,
                expires_at,
            ),
        )

    def consume_auth_code(
        self,
        conn: sqlite3.Connection,
        *,
        code_hash: str,
        client_id: str,
        redirect_uri: str,
        now_ts: float,
    ) -> tuple[str, str, str] | None:
        raw = object_of(
            conn.execute(
                """
                SELECT code_challenge, code_challenge_method, scope, expires_at, used
                FROM mcp_oauth_codes
                WHERE code_hash = ? AND client_id = ? AND redirect_uri = ?
                """,
                (code_hash, client_id, redirect_uri),
            ).fetchone
        )
        if raw is None:
            return None
        row = _row(raw)
        if _cell_int(row[4]) != 0 or _cell_float(row[3]) <= now_ts:
            return None
        _ = conn.execute("UPDATE mcp_oauth_codes SET used = 1 WHERE code_hash = ?", (code_hash,))
        return _cell_str(row[0]), _cell_str(row[1]), _cell_str(row[2])

    def store_token(
        self,
        conn: sqlite3.Connection,
        *,
        token_hash: str,
        token_kind: str,
        client_id: str,
        scope: str,
        expires_at: float,
        now: str,
    ) -> None:
        _ = conn.execute(
            """
            INSERT INTO mcp_oauth_tokens (
                token_hash, token_kind, client_id, scope, expires_at, revoked, created_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?)
            """,
            (token_hash, token_kind, client_id, scope, expires_at, now),
        )

    def verify_token(
        self,
        conn: sqlite3.Connection,
        *,
        token_hash: str,
        token_kind: str,
        now_ts: float,
    ) -> tuple[str, str] | None:
        raw = object_of(
            conn.execute(
                """
                SELECT client_id, scope, expires_at, revoked
                FROM mcp_oauth_tokens
                WHERE token_hash = ? AND token_kind = ?
                """,
                (token_hash, token_kind),
            ).fetchone
        )
        if raw is None:
            return None
        row = _row(raw)
        if _cell_int(row[3]) != 0 or _cell_float(row[2]) <= now_ts:
            return None
        return _cell_str(row[0]), _cell_str(row[1])

    def revoke_token(self, conn: sqlite3.Connection, *, token_hash: str) -> None:
        _ = conn.execute(
            "UPDATE mcp_oauth_tokens SET revoked = 1 WHERE token_hash = ?", (token_hash,)
        )
