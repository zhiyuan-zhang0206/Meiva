"""The selected agent refresh composes pending and token usage reads."""

from collections.abc import Sequence

import psycopg
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import BaseMessage

from base.agents.inbox.insert import insert_inbound_message
from base.config import settings
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.support.checkpoints.unreadable import put_unreadable_head


@pytest.fixture
def test_client(db_conn: psycopg.Connection):
    """TestClient + lifespan, same harness as the standalone endpoint tests."""
    with gateway_test_client() as client:
        yield client


def _put_checkpoint(agent_id: int, messages: Sequence[BaseMessage]) -> None:
    """Write channel_values.messages directly (same helper shape as
    test_token_usage.py): the composed reads only care about what is stored."""
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.postgres import PostgresSaver

    from base.config import settings

    ckpt = empty_checkpoint()
    ckpt["channel_values"] = {"messages": messages}
    ckpt["channel_versions"] = {"messages": "1", "__start__": "1"}
    with PostgresSaver.from_conn_string(settings.data_plane.db_url) as saver:
        saver.setup()
        saver.put(
            config={"configurable": {"thread_id": str(agent_id), "checkpoint_ns": ""}},
            checkpoint=ckpt,
            metadata={"source": "input", "step": 1, "parents": {}},
            new_versions={"messages": "1"},
        )


def _usage_message(input_tokens: int, output_tokens: int, reasoning: int):
    from langchain_core.messages import AIMessage

    return AIMessage(
        content="hello",
        usage_metadata={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "output_token_details": {"reasoning": reasoning},
        },
    )


def test_snapshot_composes_pending_and_token_usage(
    db_conn: psycopg.Connection, test_client: TestClient, database: Database, event_bus: EventBus
) -> None:
    tid = create_agent(db_conn)
    db_conn.execute(
        "INSERT INTO agents_meta (id, status, birth_config) "
        "VALUES (%s, 'idling', jsonb_build_object('llm_model', 'deepseek-flash'))",
        (tid,),
    )
    db_conn.commit()
    _put_checkpoint(tid, [_usage_message(100, 20, 7)])
    pending_id = insert_inbound_message(
        db_conn, tid, "queued question", source="user", bus=event_bus, database=database
    )

    resp = test_client.get(f"/api/agents/{tid}/conversation-snapshot")
    assert resp.status_code == 200
    body = resp.json()

    assert set(body) == {"token_usage", "pending"}

    # Token section: same values as the standalone endpoint (its scan
    # contract is covered in test_token_usage.py; here: the composition).
    assert body["token_usage"]["input_tokens"] == 100
    assert body["token_usage"]["output_tokens"] == 20
    assert body["token_usage"]["reasoning_tokens"] == 7
    assert body["token_usage"]["max_input_tokens"] > 0

    # Pending section: the same list GET .../pending serves.
    assert [p["id"] for p in body["pending"]] == [pending_id]
    assert [p["content"] for p in body["pending"]] == ["queued question"]


def test_snapshot_sections_match_the_standalone_endpoints(
    db_conn: psycopg.Connection, test_client: TestClient, database: Database, event_bus: EventBus
) -> None:
    """No drift: each composed section equals the standalone endpoint's own
    response for the same state (read side by side)."""
    tid = create_agent(db_conn)
    _put_checkpoint(tid, [_usage_message(42, 2, 0)])
    insert_inbound_message(db_conn, tid, "queued", source="user", bus=event_bus, database=database)

    snap = test_client.get(f"/api/agents/{tid}/conversation-snapshot").json()
    assert snap["token_usage"] == test_client.get(f"/api/agents/{tid}/token-usage").json()
    assert snap["pending"] == test_client.get(f"/api/agents/{tid}/pending").json()


def test_snapshot_nonexistent_agent_404(
    db_conn: psycopg.Connection, test_client: TestClient
) -> None:
    resp = test_client.get("/api/agents/999999/conversation-snapshot")
    assert resp.status_code == 404


def test_snapshot_repairs_pending_when_token_checkpoint_is_unavailable(
    db_conn: psycopg.Connection, test_client: TestClient
) -> None:
    tid = create_agent(db_conn)
    put_unreadable_head(settings.data_plane.db_url, tid)
    response = test_client.get(f"/api/agents/{tid}/conversation-snapshot")
    assert response.status_code == 200
    assert response.json()["token_usage"]["input_tokens"] == 0
    assert response.json()["pending"] == []


def test_snapshot_pending_carries_quote_like_the_standalone_endpoint(
    db_conn: psycopg.Connection, test_client: TestClient, database: Database, event_bus: EventBus
) -> None:
    tid = create_agent(db_conn)
    _put_checkpoint(tid, [_usage_message(1, 1, 0)])
    insert_inbound_message(
        db_conn,
        tid,
        "quoted question",
        source="user",
        payload={
            "quote": {
                "source_agent_id": tid,
                "source_item_id": "item-1",
                "author": "Agent",
                "text": "selected text",
            }
        },
        bus=event_bus,
        database=database,
    )
    insert_inbound_message(db_conn, tid, "plain", source="user", bus=event_bus, database=database)

    snap = test_client.get(f"/api/agents/{tid}/conversation-snapshot").json()
    assert snap["pending"] == test_client.get(f"/api/agents/{tid}/pending").json()
    quoted, plain = snap["pending"]
    assert quoted["quote"]["text"] == "selected text"
    assert quoted["quote"]["author"] == "Agent"
    assert plain["quote"] is None


def test_snapshot_keeps_legacy_agent_and_pending_headers(
    db_conn: psycopg.Connection, test_client: TestClient
) -> None:
    agent = create_agent(db_conn)
    _put_checkpoint(agent, [_usage_message(9, 2, 0)])
    snapshot = test_client.get(
        f"/api/agents/{agent}/conversation-snapshot", headers={"X-Meiva-Pending-Bridge": "1"}
    )
    assert snapshot.status_code == 200
    assert snapshot.headers["cache-control"] == "no-store"
    assert "x-meiva-pending-bridge" in snapshot.headers["vary"].lower()
    usage = snapshot.json()["token_usage"]
    assert usage["input_tokens"] == 9
    assert usage["max_input_tokens"] == 0
    assert usage == test_client.get(f"/api/agents/{agent}/token-usage").json()


def test_snapshot_retains_checkpoint_counts_with_malformed_model_pins(
    db_conn: psycopg.Connection, test_client: TestClient
) -> None:
    agent = create_agent(db_conn)
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta (id, status, config_overlay) VALUES (%s, 'idling', '[]'::jsonb)",
            (agent,),
        )
    _put_checkpoint(agent, [_usage_message(13, 2, 0)])
    response = test_client.get(f"/api/agents/{agent}/conversation-snapshot")
    assert response.status_code == 200
    usage = response.json()["token_usage"]
    assert usage["input_tokens"] == 13
    assert usage["max_input_tokens"] == 0
