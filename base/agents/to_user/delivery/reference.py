from __future__ import annotations

from datetime import datetime

from psycopg import Connection, sql
from psycopg.rows import dict_row

from base.agents.incarnation.visibility import promote_on_human_contact
from base.agents.to_user.delivery.store import (
    COLUMNS,
    DELIVERY_MODE_SQL,
    DeliveryConflictError,
    has_unseen,
)
from base.agents.to_user.delivery.visibility import present_sql, reference_schema
from base.api_contracts.user_delivery import UserDeliveryMode, UserMessage
from base.events.notifications.publish import stage_unread_delivery


class PublicationKeyConflictError(DeliveryConflictError):
    def __init__(self, publication_id: int) -> None:
        self.publication_id = publication_id
        super().__init__("This publication key already identifies different content")


class StoredPublication(UserMessage):
    runtime_source_key: bytes | None = None

    def with_content(self, content: str | None) -> UserMessage:
        return UserMessage.model_validate(
            {
                **self.model_dump(exclude={"runtime_source_key"}),
                "content": content,
            }
        )


def record_reference(
    conn: Connection,
    agent_id: int,
    business_key: str,
    source_key: bytes,
    *,
    mode: UserDeliveryMode,
    created_at: datetime,
) -> StoredPublication:
    if len(source_key) != 32 or mode is UserDeliveryMode.SDK:
        raise ValueError("Expected a canonical automatic reply reference")
    if not reference_schema(conn):
        raise RuntimeError("Publication reference schema has not been expanded")
    had_unread = has_unseen(conn, agent_id)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO agent_publications (
                agent_id, source_key, runtime_source_key, mode, suggestions, created_at
            )
            SELECT %s,%s,%s,%s,'[]'::jsonb,%s
            WHERE EXISTS (
                SELECT FROM agent_runtime_events e JOIN agent_runtime_streams s USING (agent_id)
                WHERE e.agent_id=%s AND e.source_key=%s AND s.active AND e.visible
                  AND e.kind='reply' AND e.provenance IN ('provider','native')
                  AND (e.binding_id IS NOT NULL OR e.checkpoint_id IS NOT NULL)
            )
            ON CONFLICT (agent_id, source_key) DO NOTHING
            """,
            (agent_id, business_key, source_key, mode.value, created_at, agent_id, source_key),
        )
        inserted = cur.rowcount == 1
        cur.execute(
            sql.SQL(
                "SELECT {}, runtime_source_key FROM agent_publications "
                "WHERE agent_id=%s AND source_key=%s"
            ).format(sql.SQL(COLUMNS)),
            (agent_id, business_key),
        )
        row = cur.fetchone()
        if row is None:
            raise DeliveryConflictError("No eligible indexed reply for this publication")
        publication = StoredPublication.model_validate(row)
    if (publication.runtime_source_key, publication.mode) != (source_key, mode):
        raise PublicationKeyConflictError(publication.id)
    if inserted:
        _ = promote_on_human_contact(conn, agent_id)
        stage_unread_delivery(conn, agent_id, "A reply is ready to read.", had_unread=had_unread)
    return publication


def read_publications(
    conn: Connection,
    agent_id: int,
    *,
    floor: int = 0,
    limit: int | None = None,
    newest: bool = False,
) -> list[StoredPublication]:
    expanded = reference_schema(conn)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            sql.SQL(
                "SELECT {columns}{reference} FROM agent_publications "
                "WHERE agent_id=%s AND id>%s AND {present} ORDER BY id {order} LIMIT %s"
            ).format(
                columns=sql.SQL(COLUMNS),
                reference=sql.SQL(", runtime_source_key" if expanded else ""),
                present=present_sql(expanded=expanded),
                order=sql.SQL("DESC" if newest else "ASC"),
            ),
            (agent_id, floor, limit),
        )
        return [StoredPublication.model_validate(row) for row in cur.fetchall()]


def read_publication_feed(
    conn: Connection,
    agent_id: int,
    *,
    default_mode: UserDeliveryMode,
    pending: bool,
    after_id: int,
    limit: int,
    newest: bool,
) -> tuple[UserDeliveryMode, int, list[StoredPublication]]:
    expanded = reference_schema(conn)
    with conn.cursor(row_factory=dict_row) as cur:
        _ = cur.execute(
            sql.SQL("""
                SELECT {delivery_mode} AS feed_mode, COALESCE(s.seen_id, 0) AS feed_seen_id,
                       page.id, page.agent_id, page.mode, page.source_key, page.content,
                       page.suggestions, page.created_at, page.id <= COALESCE(s.seen_id, 0) AS seen
                       {outer_reference}
                FROM agents_meta m
                LEFT JOIN agent_publication_seen s ON s.agent_id = m.id
                LEFT JOIN LATERAL (
                    SELECT id, agent_id, mode, source_key, content, suggestions, created_at
                           {reference}
                    FROM agent_publications
                    WHERE agent_id = m.id AND id > GREATEST(%s, CASE WHEN %s THEN s.seen_id END)
                      AND {present}
                    ORDER BY id {order} LIMIT %s
                ) page ON true
                WHERE m.id = %s
                ORDER BY page.id ASC
                """).format(
                delivery_mode=DELIVERY_MODE_SQL,
                reference=sql.SQL(", runtime_source_key" if expanded else ""),
                outer_reference=sql.SQL(", page.runtime_source_key" if expanded else ""),
                present=present_sql(expanded=expanded),
                order=sql.SQL("DESC" if newest else "ASC"),
            ),
            (default_mode.value, after_id, pending, limit, agent_id),
        )
        rows: list[dict[str, object]] = cur.fetchall()
    if not rows:
        raise LookupError(f"agent {agent_id} does not exist")
    raw_mode: object = rows[0]["feed_mode"]
    cursor: object = rows[0]["feed_seen_id"]
    if not isinstance(cursor, int):
        raise TypeError("seen cursor must be an integer")
    mode = UserDeliveryMode(raw_mode)
    publications: list[StoredPublication] = []
    for row in rows:
        if row["id"] is not None:
            del row["feed_mode"], row["feed_seen_id"]
            publications.append(StoredPublication.model_validate(row))
    return mode, cursor, publications
