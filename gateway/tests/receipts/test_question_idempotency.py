from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from base.events.live.bus import EventBus
from base.events.live.tests.live_capture import recorded_events
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.events.test_questions_endpoint import (
    answer_body,
    answers_path,
    insert_question,
    seed_agent,
)
from gateway.tests.support.live_events.faults import unpublishable_bus
from gateway.tests.support.live_events.wakes import recording_wakes


def test_concurrent_resolution_replays_one_reply(db_conn: psycopg.Connection) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "question")
    path = answers_path(agent)
    with gateway_test_client() as client, ThreadPoolExecutor(max_workers=4) as executor:

        def resolve() -> dict[str, object]:
            response = client.post(
                path,
                json=answer_body(question, "yes"),
                headers={"Idempotency-Key": "answer-once", "Idempotency-Scope": "principal-v1"},
            )
            assert response.status_code == 201
            return response.json()

        results = [future.result() for future in [executor.submit(resolve) for _ in range(4)]]
        assert len({result["inbound_id"] for result in results}) == 1
        changed = client.post(
            path,
            json=answer_body(question, "no"),
            headers={"Idempotency-Key": "answer-once", "Idempotency-Scope": "principal-v1"},
        )
        assert changed.status_code == 409
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM inbound_messages WHERE agent_id = %s", (agent,))
        assert cur.fetchone() == (1,)


def test_later_answer_requires_a_new_open_question(db_conn: psycopg.Connection) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "Question")
    path = answers_path(agent)
    with gateway_test_client() as client:
        body = answer_body(question, "yes")
        first = client.post(
            path,
            json=body,
            headers={"Idempotency-Key": "read-1", "Idempotency-Scope": "principal-v1"},
        )
        replay = client.post(
            path,
            json=body,
            headers={"Idempotency-Key": "read-1", "Idempotency-Scope": "principal-v1"},
        )
        later = client.post(
            path,
            json=body,
            headers={"Idempotency-Key": "read-2", "Idempotency-Scope": "principal-v1"},
        )
    assert first.status_code == replay.status_code == 201
    assert later.status_code == 409
    assert first.json()["inbound_id"] == replay.json()["inbound_id"]
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone() == (1,)


def test_resolution_recovers_after_committed_wake_failure(
    db_conn: psycopg.Connection, event_bus: EventBus
) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "question")
    path = answers_path(agent)

    with gateway_test_client(raise_server_exceptions=False) as client:
        client.app.state.bus = unpublishable_bus()
        first = client.post(
            path,
            json=answer_body(question, "yes"),
            headers={"Idempotency-Key": "lost-tail", "Idempotency-Scope": "principal-v1"},
        )
        assert first.status_code == 500
        client.app.state.bus = event_bus
        second = client.post(
            path,
            json=answer_body(question, "yes"),
            headers={"Idempotency-Key": "lost-tail", "Idempotency-Scope": "principal-v1"},
        )
        assert second.status_code == 201
    with db_conn.cursor() as cur:
        cur.execute("SELECT id FROM inbound_messages WHERE agent_id=%s", (agent,))
        assert cur.fetchall() == [(second.json()["inbound_id"],)]


def test_missing_key_cannot_mutate_question(db_conn: psycopg.Connection) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "original")
    path = answers_path(agent)
    with gateway_test_client() as client:
        assert client.post(path, json=answer_body(question, "yes")).status_code == 422
    assert db_conn.execute(
        "SELECT title, resolved_at FROM agent_questions WHERE agent_id=%s", (agent,)
    ).fetchall() == [("original", None)]
    assert db_conn.execute("SELECT count(*) FROM inbound_messages").fetchone() == (0,)
    assert db_conn.execute("SELECT count(*) FROM keyed_operation_receipts").fetchone() == (0,)


@pytest.mark.parametrize("inbound_status", ["pending", "claimed", "done"])
def test_replay_after_failed_hints_recovers_visibility_and_question_invalidation(
    db_conn: psycopg.Connection, event_bus: EventBus, inbound_status: str
) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "question")
    _ = db_conn.execute("UPDATE agents_meta SET display_to_user=false WHERE id=%s", (agent,))
    db_conn.commit()
    path = answers_path(agent)
    body = answer_body(question, "yes")
    headers = {"Idempotency-Key": "retry-hints", "Idempotency-Scope": "principal-v1"}
    with gateway_test_client(raise_server_exceptions=False) as client:
        client.app.state.bus = unpublishable_bus()
        assert client.post(path, json=body, headers=headers).status_code == 500
        row = db_conn.execute(
            "SELECT id FROM inbound_messages WHERE agent_id=%s", (agent,)
        ).fetchone()
        assert row is not None
        inbound_id = row[0]
        assert db_conn.execute(
            "SELECT display_to_user FROM agents_meta WHERE id=%s", (agent,)
        ).fetchone() == (True,)
        _ = db_conn.execute(
            "UPDATE inbound_messages SET status=%s, claimed_at=now() WHERE id=%s",
            (inbound_status, inbound_id),
        )
        db_conn.commit()
        client.app.state.bus = event_bus
        with recording_wakes(event_bus, agent) as wakes, recorded_events(event_bus) as events:
            replay = client.post(path, json=body, headers=headers)
            if inbound_status == "pending":
                wakes.settle(1)
            else:
                wakes.quiet()
            assert wakes.count() == int(inbound_status == "pending")
    assert replay.status_code == 201
    assert replay.json()["inbound_id"] == inbound_id
    roles = [event["role"] for event in events]
    assert "question_resolved" in roles and "agent_updated" in roles
    assert ("inbound_arrived" in roles) == (inbound_status == "pending")
    assert db_conn.execute(
        "SELECT action FROM notification_events WHERE agent_id=%s", (agent,)
    ).fetchall() == [("retract",)]
