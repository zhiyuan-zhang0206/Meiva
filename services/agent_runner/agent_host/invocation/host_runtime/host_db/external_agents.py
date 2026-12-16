from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypeGuard

from base.agents.to_user.steps.model import AgentSteps
from base.api_contracts.ask import AnswerQuestions, AskBatch, AskResult
from base.api_contracts.live_chat import ChatViewState, ChatViewWrite
from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItemIn
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of, object_sequence

from . import (
    external_displays,
    external_questions,
    external_steps,
    external_subscriptions,
    external_work_steps,
)
from .external_displays import ExternalReplyItem
from .external_questions import ExternalPendingQuestion
from .external_subscriptions import ExternalSubscription
from .external_work_steps import ExternalWorkStepItem, WorkStepInput
from .oauth_store import (
    OAuthClientRecord,
    bind_principal_identity,
    consume_auth_code,
    get_oauth_client,
    get_principal_identity,
    issue_auth_code,
    register_oauth_client,
    revoke_token,
    store_token,
    verify_token,
)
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
    quote_json: str | None = None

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
            quote_json=_cell_opt_str(row[8]) if len(row) > 8 else None,
        )


def _taken_aliases(conn: sqlite3.Connection, used_aliases: Collection[int]) -> set[int]:
    taken = {a for a in used_aliases if not isinstance(a, bool) and a >= 1}
    rows = object_sequence(
        conn.execute(
            """
            SELECT alias FROM external_agents
            UNION ALL
            SELECT agent_id FROM local_agent_summary
            UNION ALL
            SELECT agent_id FROM peer_agent_summary_cache
            UNION ALL
            SELECT agent_id FROM host_agents
            """
        ).fetchall()
    )
    for raw_row in rows:
        val = _cell_int(_row(raw_row)[0])
        if val >= 1:
            taken.add(val)
    return taken


class AmbiguousAgentAliasError(ValueError):
    alias: int
    candidates: tuple[ExternalAgentRecord, ...]

    def __init__(self, alias: int, candidates: Sequence[ExternalAgentRecord]) -> None:
        self.alias = alias
        self.candidates = tuple(candidates)
        choices = ", ".join(
            f"(uuid={item.uuid}, label={item.label!r}, connected_host={item.connected_host!r})"
            for item in self.candidates
        )
        super().__init__(
            f"Alias {alias} is ambiguous across multiple agents: {choices}; address by UUID."
        )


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
        used_aliases: Collection[int] = (),
    ) -> ExternalAgentRecord:
        existing = self.get_by_client_name(conn, client_name)
        chosen_label = "" if label is None else label.strip()
        if not chosen_label:
            raise ValueError("claim_identity requires a non-empty label")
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

        taken = _taken_aliases(conn, used_aliases)
        next_alias = 1
        while next_alias in taken:
            next_alias += 1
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

    def list_by_alias(self, conn: sqlite3.Connection, alias: int) -> list[ExternalAgentRecord]:
        rows = object_sequence(
            conn.execute(
                """
                SELECT alias, uuid, client_name, label, harness, connected_host,
                       status, last_seen_at, created_at, metadata_json
                FROM external_agents WHERE alias = ? ORDER BY uuid ASC
                """,
                (alias,),
            ).fetchall()
        )
        return [ExternalAgentRecord.from_row(row) for row in rows]

    def get_by_alias(self, conn: sqlite3.Connection, alias: int) -> ExternalAgentRecord | None:
        matches = self.list_by_alias(conn, alias)
        if not matches:
            return None
        if len(matches) > 1:
            raise AmbiguousAgentAliasError(alias, matches)
        return matches[0]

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

    def update_label(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        label: str,
        now: str,
    ) -> ExternalAgentRecord:
        chosen_label = label.strip()
        if not chosen_label:
            raise ValueError("label must not be blank")
        cursor = conn.execute(
            """
            UPDATE external_agents
            SET label = ?, last_seen_at = ?
            WHERE uuid = ?
            """,
            (chosen_label, now, agent_uuid),
        )
        if cursor.rowcount <= 0:
            raise KeyError(agent_uuid)
        updated = self.get_by_uuid(conn, agent_uuid)
        if updated is None:
            raise RuntimeError("External agent disappeared after label update")
        self._emit_agent_outbox(conn, updated, now=now)
        return updated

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
        quote_json: str | None = None,
    ) -> tuple[ExternalInboxItem, bool]:
        existing_raw = object_of(
            conn.execute(
                """
                SELECT id, agent_uuid, from_principal, from_alias, content,
                       operation_key, created_at, acked_at, quote_json, quote_json
                FROM external_agent_inbox WHERE agent_uuid = ? AND operation_key = ?
                """,
                (agent_uuid, operation_key),
            ).fetchone
        )
        if existing_raw is not None:
            return ExternalInboxItem.from_row(existing_raw), False
        cursor = conn.execute(
            "INSERT INTO external_agent_inbox (agent_uuid, from_principal, from_alias, content, operation_key, created_at, quote_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (agent_uuid, from_principal, from_alias, content, operation_key, now, quote_json),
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
                "quote_json": quote_json,
            },
            updated_at=now,
            compact_entity=False,
        )
        created_raw = object_of(
            conn.execute(
                """
                SELECT id, agent_uuid, from_principal, from_alias, content,
                       operation_key, created_at, acked_at, quote_json, quote_json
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
                       operation_key, created_at, acked_at, quote_json
                FROM external_agent_inbox
                WHERE agent_uuid = ? AND id > ? AND acked_at IS NULL
                ORDER BY id ASC LIMIT ?
            """
        else:
            sql = """
                SELECT id, agent_uuid, from_principal, from_alias, content,
                       operation_key, created_at, acked_at, quote_json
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
                               operation_key, created_at, acked_at, quote_json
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
                            "quote_json": item.quote_json,
                        },
                        updated_at=now,
                        compact_entity=False,
                    )
        return acked

    def display_to_user(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        content: str | None,
        suggestions: Sequence[str] = (),
        inbox_id: int | None = None,
        reply_key: str,
        now: str,
    ) -> ExternalReplyItem:
        return external_displays.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content=content,
            suggestions=suggestions,
            inbox_id=inbox_id,
            reply_key=reply_key,
            now=now,
        )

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
        return self.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content=content,
            suggestions=(),
            inbox_id=inbox_id,
            reply_key=reply_key,
            now=now,
        )

    def list_displays(
        self, conn: sqlite3.Connection, agent_uuid: str, *, limit: int = 50
    ) -> list[ExternalReplyItem]:
        return external_displays.list_displays(conn, agent_uuid, limit=limit)

    def read_chat_view(self, conn: sqlite3.Connection, agent_uuid: str) -> ChatViewState:
        return external_displays.read_external_chat_view(conn, agent_uuid)

    def write_chat_view(
        self, conn: sqlite3.Connection, agent_uuid: str, command: ChatViewWrite, *, now: str
    ) -> ChatViewState:
        return external_displays.write_external_chat_view(conn, agent_uuid, command, now=now)

    def visible_publication_ids(self, conn: sqlite3.Connection, agent_uuid: str) -> dict[int, int]:
        return external_displays.visible_publication_ids(conn, agent_uuid)

    def update_status(
        self, conn: sqlite3.Connection, agent_uuid: str, *, status: str, now: str
    ) -> ExternalAgentRecord | None:
        if status not in {"online", "running", "idling"}:
            raise ValueError(f"Invalid external agent status: {status!r}")
        if self.get_by_uuid(conn, agent_uuid) is None:
            return None
        _ = conn.execute(
            "UPDATE external_agents SET status = ?, last_seen_at = ? WHERE uuid = ?",
            (status, now, agent_uuid),
        )
        updated = self.get_by_uuid(conn, agent_uuid)
        if updated is not None:
            self._emit_agent_outbox(conn, updated, now=now)
        return updated

    def read_latest_reply(
        self, conn: sqlite3.Connection, agent_uuid: str
    ) -> ExternalReplyItem | None:
        return external_displays.read_latest_reply(conn, agent_uuid)

    def ask_questions(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        body: AskBatch,
        operation_key: str,
        now: datetime,
    ) -> AskResult:
        return external_questions.ask_questions(
            conn, agent_uuid=agent_uuid, body=body, operation_key=operation_key, now=now
        )

    def close_question(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        question_id: int,
        now: str,
    ) -> None:
        external_questions.close_question(
            conn, agent_uuid=agent_uuid, question_id=question_id, now=now
        )

    def list_open_questions(
        self, conn: sqlite3.Connection, agent_uuid: str
    ) -> list[ExternalPendingQuestion]:
        return external_questions.list_open_questions(conn, agent_uuid)

    def answer_questions(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        body: AnswerQuestions,
        operation_key: str,
        from_principal: str = "user",
        now: str,
    ) -> tuple[int, bool] | list[ExternalPendingQuestion]:
        def _enqueue(content: str, op_key: str) -> tuple[int, bool]:
            item, inserted = self.enqueue_inbox(
                conn,
                agent_uuid=agent_uuid,
                from_principal=from_principal,
                from_alias=None,
                content=content,
                operation_key=op_key,
                now=now,
            )
            return item.id, inserted

        return external_questions.answer_questions(
            conn,
            agent_uuid=agent_uuid,
            body=body,
            operation_key=operation_key,
            enqueue_reply=_enqueue,
            now=now,
        )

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
        expires_at: str | None = None,
        prev_secret_until: str | None = None,
    ) -> ExternalSubscription:
        return external_subscriptions.create_subscription(
            conn,
            subscription_id=subscription_id,
            agent_uuid=agent_uuid,
            event_types=event_types,
            delivery_mode=delivery_mode,
            webhook_url=webhook_url,
            hmac_secret=hmac_secret,
            now=now,
            expires_at=expires_at,
            prev_secret_until=prev_secret_until,
        )

    def list_subscriptions(
        self, conn: sqlite3.Connection, *, agent_uuid: str | None = None
    ) -> tuple[ExternalSubscription, ...]:
        return external_subscriptions.list_subscriptions(conn, agent_uuid=agent_uuid)

    def delete_subscription(
        self, conn: sqlite3.Connection, subscription_id: str, *, now: str
    ) -> bool:
        return external_subscriptions.delete_subscription(conn, subscription_id, now=now)

    def advance_subscription_cursor(
        self, conn: sqlite3.Connection, subscription_id: str, cursor_val: int
    ) -> None:
        external_subscriptions.advance_subscription_cursor(conn, subscription_id, cursor_val)

    def register_oauth_client(
        self,
        conn: sqlite3.Connection,
        *,
        client_id: str,
        client_name: str,
        redirect_uris: tuple[str, ...],
        now: str,
    ) -> OAuthClientRecord:
        return register_oauth_client(
            conn, client_id=client_id, client_name=client_name, redirect_uris=redirect_uris, now=now
        )

    def get_oauth_client(
        self, conn: sqlite3.Connection, client_id: str
    ) -> OAuthClientRecord | None:
        return get_oauth_client(conn, client_id)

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
        issue_auth_code(
            conn,
            code_hash=code_hash,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            expires_at=expires_at,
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
        return consume_auth_code(
            conn, code_hash=code_hash, client_id=client_id, redirect_uri=redirect_uri, now_ts=now_ts
        )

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
        store_token(
            conn,
            token_hash=token_hash,
            token_kind=token_kind,
            client_id=client_id,
            scope=scope,
            expires_at=expires_at,
            now=now,
        )

    def verify_token(
        self,
        conn: sqlite3.Connection,
        *,
        token_hash: str,
        token_kind: str,
        now_ts: float,
    ) -> tuple[str, str] | None:
        return verify_token(conn, token_hash=token_hash, token_kind=token_kind, now_ts=now_ts)

    def revoke_token(self, conn: sqlite3.Connection, *, token_hash: str) -> None:
        revoke_token(conn, token_hash=token_hash)

    def bind_principal_identity(
        self, conn: sqlite3.Connection, *, principal: str, agent_uuid: str, now: str
    ) -> None:
        bind_principal_identity(conn, principal=principal, agent_uuid=agent_uuid, now=now)

    def get_principal_identity(self, conn: sqlite3.Connection, principal: str) -> str | None:
        return get_principal_identity(conn, principal)

    def upsert_work_steps(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        turn_key: str,
        steps: Sequence[WorkStepInput],
        inbox_id: int | None = None,
        display_id: int | None = None,
        now: str,
    ) -> list[ExternalWorkStepItem]:
        return external_work_steps.upsert_work_steps(
            conn,
            agent_uuid=agent_uuid,
            turn_key=turn_key,
            steps=steps,
            inbox_id=inbox_id,
            display_id=display_id,
            now=now,
        )

    def list_work_steps(
        self, conn: sqlite3.Connection, agent_uuid: str, *, turn_key: str | None = None
    ) -> list[ExternalWorkStepItem]:
        return external_work_steps.list_work_steps(conn, agent_uuid, turn_key=turn_key)

    def read_steps(self, conn: sqlite3.Connection, agent_uuid: str) -> AgentSteps:
        return external_steps.read_external_steps(conn, agent_uuid)

    def write_steps(
        self,
        conn: sqlite3.Connection,
        *,
        agent_uuid: str,
        items: Sequence[StepItemIn],
        now: datetime,
        max_visible_items: int = 6,
    ) -> AgentStepsSnapshot:
        return external_steps.write_external_steps(
            conn,
            agent_uuid=agent_uuid,
            items=items,
            now=now,
            max_visible_items=max_visible_items,
        )
