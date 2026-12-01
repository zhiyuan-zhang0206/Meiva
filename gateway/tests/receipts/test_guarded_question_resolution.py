from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient

from base.events.live.bus import EventBus
from gateway.tests.auth.gateway_config import GatewayTestClient, gateway_test_client
from gateway.tests.events.test_questions_endpoint import (
    answer_body,
    answers_path,
    insert_question,
    seed_agent,
)
from gateway.tests.support.live_events.faults import unpublishable_bus
from gateway.tests.support.openapi_document.document import openapi_document

# meiva:note
# An isolated credential for the keyed question-resolution tests.
SECRET = "guarded-question-test-secret"  # noqa: S105
HEADERS = {"Idempotency-Key": "intent", "Idempotency-Scope": "principal-v1"}


@pytest.fixture
def client() -> Iterator[GatewayTestClient]:
    with gateway_test_client(
        cluster_secret=SECRET,
        headers={"Authorization": f"Bearer {SECRET}"},
        raise_server_exceptions=False,
    ) as value:
        yield value


def _path(agent: int) -> str:
    return answers_path(agent)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Idempotency-Key": "intent"},
        {"Idempotency-Scope": "principal-v1"},
        {**HEADERS, "Idempotency-Key": ""},
        {**HEADERS, "Idempotency-Key": "x" * 129},
        {**HEADERS, "Idempotency-Scope": "wrong"},
    ],
)
def test_required_identity_rejects_before_effects(
    client: TestClient, db_conn: psycopg.Connection, headers: dict[str, str]
) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "Question")
    result = client.post(_path(agent), json=answer_body(question, "yes"), headers=headers)
    assert result.status_code == 422
    assert db_conn.execute(
        "SELECT resolved_at FROM agent_questions WHERE id=%s", (question,)
    ).fetchone() == (None,)
    assert db_conn.execute("SELECT count(*) FROM keyed_operation_receipts").fetchone() == (0,)
    assert db_conn.execute("SELECT count(*) FROM inbound_messages").fetchone() == (0,)


def test_concurrent_answer_reply_replays_one_inbound(
    client: TestClient, db_conn: psycopg.Connection
) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "Question")
    path = _path(agent)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(client.post, path, json=answer_body(question, "yes"), headers=HEADERS)
            for _ in range(4)
        ]
        results = [future.result(timeout=10) for future in futures]
    assert all(result.status_code == 201 for result in results), [r.text for r in results]
    assert len({r.json()["inbound_id"] for r in results}) == 1
    assert (
        client.post(path, json=answer_body(question, "changed"), headers=HEADERS).status_code == 409
    )
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone() == (1,)


def test_lost_tail_replays_after_question_deletion_without_touching_later_row(
    client: GatewayTestClient, db_conn: psycopg.Connection, event_bus: EventBus
) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "A")
    path = _path(agent)
    body = answer_body(question, "yes")

    client.app.state.bus = unpublishable_bus()
    assert client.post(path, json=body, headers=HEADERS).status_code == 500
    client.app.state.bus = event_bus
    original = db_conn.execute(
        "SELECT id FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone()
    assert original is not None
    later = insert_question(db_conn, agent, "B")
    db_conn.execute("DELETE FROM agent_questions WHERE id=%s", (question,))
    db_conn.commit()
    replay = client.post(path, json=body, headers=HEADERS)
    assert replay.status_code == 201 and replay.json()["inbound_id"] == original[0]
    assert db_conn.execute(
        "SELECT resolved_at FROM agent_questions WHERE id=%s", (later,)
    ).fetchone() == (None,)
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone() == (1,)


@pytest.mark.parametrize("remove", [False, True])
def test_consumed_original_reply_does_not_resurrect(
    client: TestClient, db_conn: psycopg.Connection, remove: bool
) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "A")
    path = _path(agent)
    body = answer_body(question, "yes")
    first = client.post(path, json=body, headers=HEADERS)
    assert first.status_code == 201
    inbound_id = first.json()["inbound_id"]
    if remove:
        db_conn.execute("DELETE FROM inbound_messages WHERE id=%s", (inbound_id,))
    else:
        db_conn.execute("UPDATE inbound_messages SET status='done' WHERE id=%s", (inbound_id,))
    db_conn.execute(
        "UPDATE agents_meta SET status='idling', display_to_user=FALSE WHERE id=%s", (agent,)
    )
    db_conn.commit()
    replay = client.post(path, json=body, headers=HEADERS)
    assert replay.status_code == 201 and replay.json()["inbound_id"] == inbound_id
    assert replay.json()["status"] == "idling"
    assert db_conn.execute(
        "SELECT status, display_to_user FROM agents_meta WHERE id=%s", (agent,)
    ).fetchone() == ("idling", False)
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent,)
    ).fetchone() == (0 if remove else 1,)


def test_authentication_is_rechecked_on_replay(
    client: TestClient, db_conn: psycopg.Connection
) -> None:
    agent = seed_agent(db_conn)
    question = insert_question(db_conn, agent, "Question")
    path = _path(agent)
    body = answer_body(question, "yes")
    first = client.post(path, json=body, headers=HEADERS)
    assert first.status_code == 201
    assert (
        client.post(
            path, json=body, headers={**HEADERS, "Authorization": "Bearer revoked"}
        ).status_code
        == 401
    )


def test_openapi_requires_both_identity_headers() -> None:
    route = openapi_document().paths["/api/keyed/v1/agents/{agent_id}/questions/answers"].post
    assert route is not None
    headers = {
        param.name: param.required for param in route.parameters if param.location == "header"
    }
    assert headers["Idempotency-Key"] and headers["Idempotency-Scope"]
