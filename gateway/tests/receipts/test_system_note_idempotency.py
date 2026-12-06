from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from base.agents.messages.inbound import PASSIVE_INBOUND_KEY
from base.api_contracts.idempotency import keyed_headers
from base.db import Database, fetch_one, pool
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from gateway.agents.system_note import system_note_blocking
from gateway.tests.auth.gateway_config import gateway_test_client, spawn_via_http

pytestmark = pytest.mark.usefixtures("gateway_local_runner")


@pytest.mark.parametrize("legacy_record", [False, True])
def test_system_note_replay_and_immutable_policy(
    db_conn: psycopg.Connection, legacy_record: bool
) -> None:
    with gateway_test_client() as client:
        agent = spawn_via_http(client, {}).json()["id"]
        path = f"/api/agents/{agent}/system-note"
        headers = keyed_headers("note-receipt")
        body = {"content": "Context refreshed", "note_tag": "context", "wake": False}
        legacy_body = {"content": "Context refreshed", "note_tag": "context", "resurrect": False}
        assert client.post(path, json=legacy_body, headers=headers).status_code == 422
        first = client.post(path, json=body, headers=headers)
        if legacy_record:
            assert first.status_code == 201
            db_conn.execute(
                "UPDATE inbound_messages SET payload=payload-%s::text WHERE id=%s",
                (PASSIVE_INBOUND_KEY, first.json()["inbound_id"]),
            )
            db_conn.commit()
        second = client.post(path, json=body, headers=headers)
        policy_conflict = client.post(path, json={**body, "wake": True}, headers=headers)
        content_conflict = client.post(path, json={**body, "content": "Changed"}, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json()["inbound_id"] == second.json()["inbound_id"]
    assert policy_conflict.status_code == content_conflict.status_code == 409
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM inbound_messages WHERE agent_id = %s", (agent,))
        assert cur.fetchone() == (1,)


def test_system_note_key_requires_the_principal_scope(db_conn: psycopg.Connection) -> None:
    with gateway_test_client() as client:
        agent = spawn_via_http(client, {}).json()["id"]
        response = client.post(
            f"/api/agents/{agent}/system-note",
            json={"content": "Context refreshed", "note_tag": "context", "wake": False},
            headers={"Idempotency-Key": "unscoped-note"},
        )
    assert response.status_code == 422
    assert "Idempotency-Scope" in response.text
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM inbound_messages WHERE agent_id = %s", (agent,))
        assert cur.fetchone() == (0,)


def test_concurrent_retries_return_one_inbound(
    db_conn: psycopg.Connection,
    database: Database,
    event_bus: EventBus,
    *,
    database_gate: ProcessDbGate,
) -> None:
    with db_conn.cursor() as cur:
        cur.execute("INSERT INTO agents DEFAULT VALUES RETURNING id")
        agent = int(fetch_one(cur, "fixture insert")[0])
    db_conn.commit()
    with (
        pool(max_size=4, gate=database_gate) as note_pool,
        ThreadPoolExecutor(max_workers=4) as executor,
    ):

        def send() -> int:
            return system_note_blocking(
                database,
                event_bus,
                note_pool,
                agent,
                "note",
                "system",
                "context",
                client_message_id="concurrent-note",
                wake=False,
            )

        receipts = [future.result() for future in [executor.submit(send) for _ in range(4)]]
    assert len(set(receipts)) == 1
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM inbound_messages WHERE agent_id = %s", (agent,))
        assert cur.fetchone() == (1,)


def test_missing_key_cannot_insert_system_note(db_conn: psycopg.Connection) -> None:
    with gateway_test_client() as client:
        agent = spawn_via_http(client, {}).json()["id"]
        response = client.post(
            f"/api/agents/{agent}/system-note", json={"content": "once", "note_tag": "context"}
        )
    assert response.status_code == 422
    assert db_conn.execute("SELECT count(*) FROM inbound_messages").fetchone() == (0,)
