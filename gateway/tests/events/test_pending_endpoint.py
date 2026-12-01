import psycopg
from psycopg.types.json import Jsonb

from base.agents.inbox.compact import insert_compact_request_inbound
from base.agents.inbox.insert import insert_inbound_message
from base.agents.inbox.rows import list_pending_inbounds
from base.db import Database
from base.events.live.bus import EventBus
from gateway.tests.auth.gateway_config import gateway_test_client


def _seed_agent(db_conn: psycopg.Connection) -> int:
    with db_conn.cursor() as cur:
        cur.execute("INSERT INTO agents DEFAULT VALUES RETURNING id")
        row = cur.fetchone()
        assert row is not None
        new_id = row[0]
        cur.execute(
            "INSERT INTO agents_meta (id, spawner, status) VALUES (%s, 'test', 'idling')",
            (new_id,),
        )
    db_conn.commit()
    return new_id


def _set_status(db_conn: psycopg.Connection, inbound_id: int, status: str) -> None:
    with db_conn.cursor() as cur:
        cur.execute("UPDATE inbound_messages SET status = %s WHERE id = %s", (status, inbound_id))
    db_conn.commit()


def test_pending_returns_only_pending_chat_oldest_first(
    db_conn: psycopg.Connection, database: Database, event_bus: EventBus
) -> None:
    tid = _seed_agent(db_conn)
    first = insert_inbound_message(
        db_conn, tid, "first", source="user", bus=event_bus, database=database
    )
    second = insert_inbound_message(
        db_conn, tid, "second", source="agent:3", bus=event_bus, database=database
    )
    claimed = insert_inbound_message(
        db_conn, tid, "being processed", source="user", bus=event_bus, database=database
    )
    _set_status(db_conn, claimed, "claimed")
    done = insert_inbound_message(
        db_conn, tid, "already handled", source="user", bus=event_bus, database=database
    )
    _set_status(db_conn, done, "done")
    insert_compact_request_inbound(db_conn, tid, bus=event_bus, database=database)

    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{tid}/pending")

    assert resp.status_code == 200
    items = resp.json()
    assert [it["content"] for it in items] == ["first", "second"]
    assert [it["source"] for it in items] == ["user", "agent:3"]
    assert [it["sender"] for it in items] == ["user", "agent"]
    assert [it["id"] for it in items] == [first, second]


def test_pending_carries_the_sender_category_of_each_queue_entry(
    db_conn: psycopg.Connection, database: Database, event_bus: EventBus
) -> None:
    tid = _seed_agent(db_conn)
    sources = [
        "user",
        "agent:3",
        "external_agent:codex",
        "schedule:7",
        "watcher:5",
        "shell:9",
        "system",
    ]
    for index, source in enumerate(sources):
        insert_inbound_message(
            db_conn, tid, f"m{index}", source=source, bus=event_bus, database=database
        )

    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{tid}/pending")

    assert resp.status_code == 200
    assert [it["sender"] for it in resp.json()] == [
        "user",
        "agent",
        "agent",
        "automation",
        "automation",
        "automation",
        "system",
    ]


def test_pending_empty_when_nothing_queued(db_conn: psycopg.Connection) -> None:
    tid = _seed_agent(db_conn)
    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{tid}/pending")
    assert resp.status_code == 200
    assert resp.json() == []


def test_pending_nonexistent_agent_returns_empty(db_conn: psycopg.Connection) -> None:
    with gateway_test_client() as client:
        resp = client.get("/api/agents/999999/pending")
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_pending_inbounds_helper_scopes_by_agent(
    db_conn: psycopg.Connection, database: Database, event_bus: EventBus
) -> None:
    a = _seed_agent(db_conn)
    b = _seed_agent(db_conn)
    insert_inbound_message(db_conn, a, "for a", source="user", bus=event_bus, database=database)
    insert_inbound_message(db_conn, b, "for b", source="user", bus=event_bus, database=database)
    rows = list_pending_inbounds(db_conn, a)
    assert [r.content for r in rows] == ["for a"]


def _multimodal_payload(urls: list[str]) -> dict[str, object]:
    return {
        "content_blocks": [
            {"type": "text", "text": "look at this"},
            *[{"type": "image_url", "image_url": {"url": url}} for url in urls],
        ]
    }


def test_pending_multimodal_message_carries_image_urls(
    db_conn: psycopg.Connection, database: Database, event_bus: EventBus
) -> None:
    tid = _seed_agent(db_conn)
    url = f"/api/agents/{tid}/uploads/shot.png"
    insert_inbound_message(
        db_conn,
        tid,
        "look at this",
        source="user",
        payload=_multimodal_payload([url]),
        bus=event_bus,
        database=database,
    )
    insert_inbound_message(
        db_conn, tid, "plain text", source="user", bus=event_bus, database=database
    )

    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{tid}/pending")

    assert resp.status_code == 200
    items = resp.json()
    assert [it["images"] for it in items] == [[url], None]


def test_pending_keeps_only_renderable_image_refs(
    db_conn: psycopg.Connection, database: Database, event_bus: EventBus
) -> None:
    tid = _seed_agent(db_conn)
    url = f"/api/agents/{tid}/uploads/shot.png"
    payload = _multimodal_payload(
        [
            url,
            "/api/agents/999999/uploads/shot.png",
            f"/api/agents/{tid}/uploads/notes.txt",
            "https://example.com/shot.png",
        ]
    )
    insert_inbound_message(
        db_conn,
        tid,
        "look at this",
        source="user",
        payload=payload,
        bus=event_bus,
        database=database,
    )

    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{tid}/pending")

    assert resp.status_code == 200
    assert resp.json()[0]["images"] == [url]


def test_pending_tolerates_malformed_content_blocks(
    db_conn: psycopg.Connection, database: Database, event_bus: EventBus
) -> None:
    tid = _seed_agent(db_conn)
    payload: dict[str, object] = {
        "content_blocks": [
            "not-a-block",
            {"type": "image_url"},
            {"type": "image_url", "image_url": {"url": 7}},
            {"type": "text", "text": "hi"},
        ]
    }
    insert_inbound_message(
        db_conn, tid, "hi", source="user", payload=payload, bus=event_bus, database=database
    )

    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{tid}/pending")

    assert resp.status_code == 200
    assert resp.json()[0]["images"] is None


def test_pending_upload_note_carries_upload_files_and_deterministic_id_order(
    db_conn: psycopg.Connection, database: Database, event_bus: EventBus
) -> None:
    tid = _seed_agent(db_conn)
    batch_id = "c" * 32
    insert_inbound_message(
        db_conn,
        tid,
        "Files uploaded with the next message",
        source="system:upload",
        payload={
            "upload_files": [
                {
                    "name": "shot.png",
                    "size": 512,
                    "content_type": "image/png",
                    "path": "/var/meiva/workspaces/1/uploads/shot.png",
                    "batch_id": batch_id,
                    "ordinal": 0,
                }
            ]
        },
        bus=event_bus,
        database=database,
    )
    insert_inbound_message(
        db_conn,
        tid,
        "here is the file",
        source="user",
        bus=event_bus,
        database=database,
    )

    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{tid}/pending")

    assert resp.status_code == 200
    items = resp.json()
    assert [it["sender"] for it in items] == ["system", "user"]
    assert items[0]["files"] == [
        {
            "name": "shot.png",
            "size": 512,
            "content_type": "image/png",
            "url": f"/api/agents/{tid}/uploads/{batch_id}/0",
        }
    ]
    assert items[1]["files"] is None


QUOTE_PAYLOAD: dict[str, object] = {
    "source_agent_id": 7,
    "source_item_id": "item-1",
    "author": "Agent 7",
    "text": "a selected passage",
}


def test_pending_carries_the_persisted_quote_and_null_without_one(
    db_conn: psycopg.Connection, database: Database, event_bus: EventBus
) -> None:
    tid = _seed_agent(db_conn)
    insert_inbound_message(
        db_conn,
        tid,
        "with quote",
        source="user",
        payload={"quote": QUOTE_PAYLOAD},
        bus=event_bus,
        database=database,
    )
    insert_inbound_message(db_conn, tid, "plain", source="user", bus=event_bus, database=database)

    with gateway_test_client() as client:
        items = client.get(f"/api/agents/{tid}/pending").json()

    assert [it["content"] for it in items] == ["with quote", "plain"]
    quoted, plain = items
    assert quoted["quote"]["author"] == "Agent 7"
    assert quoted["quote"]["text"] == "a selected passage"
    assert quoted["quote"]["source_agent_id"] == 7
    assert plain["quote"] is None


def test_external_pending_excludes_retained_native_claims(db_conn: psycopg.Connection) -> None:
    tid = _seed_agent(db_conn)
    _ = db_conn.execute("UPDATE agents_meta SET harness='codex' WHERE id=%s", (tid,))
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, claimed_at, payload) "
        "VALUES (%s, 'native', 'chat', 'user', 'claimed', now(), %s), "
        "(%s, 'external', 'chat', 'user', 'claimed', now(), %s)",
        (
            tid,
            Jsonb({"native_claim_lease": "lease", "harness_reconcile_deferred": "native"}),
            tid,
            Jsonb({"quote": QUOTE_PAYLOAD}),
        ),
    )
    db_conn.commit()

    with gateway_test_client() as client:
        response = client.get(f"/api/agents/{tid}/pending")

    assert response.status_code == 200
    [item] = response.json()
    assert item["content"] == "external"
    assert item["quote"]["text"] == QUOTE_PAYLOAD["text"]


def test_external_pending_excludes_deferred_claims_and_keeps_active_claims_and_pending(
    db_conn: psycopg.Connection,
) -> None:
    tid = _seed_agent(db_conn)
    _ = db_conn.execute("UPDATE agents_meta SET harness='antigravity' WHERE id=%s", (tid,))
    rows = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, claimed_at, payload) "
        "VALUES "
        "(%s, 'queued', 'chat', 'user', 'pending', NULL, NULL), "
        "(%s, 'in-flight', 'chat', 'user', 'claimed', now(), %s), "
        "(%s, 'deferred', 'chat', 'user', 'claimed', now(), %s), "
        "(%s, 'deferred-late-check', 'chat', 'user', 'claimed', now(), %s) "
        "RETURNING id, content",
        (
            tid,
            tid,
            Jsonb({"harness_input_key": "inbound-active"}),
            tid,
            Jsonb({"harness_input_key": "inbound-deferred", "harness_reconcile_deferred": True}),
            tid,
            Jsonb(
                {
                    "harness_input_key": "inbound-late",
                    "harness_reconcile_deferred": True,
                    "external_late_record_check": {"attempt": "inbound-late"},
                }
            ),
        ),
    ).fetchall()
    db_conn.commit()
    ids = {content: row_id for row_id, content in rows}

    assert [row.id for row in list_pending_inbounds(db_conn, tid)] == [
        ids["queued"],
        ids["in-flight"],
    ]

    with gateway_test_client() as client:
        response = client.get(f"/api/agents/{tid}/pending")

    assert response.status_code == 200
    assert [item["content"] for item in response.json()] == ["queued", "in-flight"]
