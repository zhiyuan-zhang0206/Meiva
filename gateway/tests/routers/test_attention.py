from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import psycopg
import pytest

from base.agents.inbox.attention.store import REMINDER_SOURCE
from base.agents.messages.kwargs import NoteTag
from base.db.tests.identity_rows import create_agent
from gateway.tests.auth.gateway_config import (
    gateway_test_client,
    gateway_test_process,
    spawn_via_http,
)

pytestmark = pytest.mark.usefixtures("gateway_local_runner")

NOW = datetime(2026, 12, 4, 16, 30, tzinfo=UTC)


def _focus_rows(conn: psycopg.Connection, client_id: str) -> list[int | None]:
    rows = conn.execute(
        "SELECT agent_id FROM user_attention_events WHERE client_id = %s ORDER BY id", (client_id,)
    ).fetchall()
    return [row[0] for row in rows]


def test_focus_posts_become_permanent_rows(db_conn: psycopg.Connection) -> None:
    agent_id = create_agent(db_conn)
    db_conn.commit()
    with gateway_test_client() as client:
        first = client.post(
            "/api/attention/focus", json={"client_id": "tab-a", "agent_id": agent_id}
        )
        second = client.post(
            "/api/attention/focus",
            content=json.dumps({"client_id": "tab-a", "agent_id": None}),
            headers={"Content-Type": "application/json"},
        )
    assert (first.status_code, second.status_code) == (204, 204)
    assert _focus_rows(db_conn, "tab-a") == [agent_id, None]


@pytest.mark.parametrize(
    "body",
    [
        {"client_id": "", "agent_id": None},
        {"client_id": "tab", "agent_id": 0},
        {"client_id": "tab"},
        {"client_id": "tab", "agent_id": None, "extra": 1},
    ],
)
def test_a_malformed_focus_body_is_refused(body: dict[str, object]) -> None:
    with gateway_test_client() as client:
        response = client.post("/api/attention/focus", json=body)
    assert response.status_code == 422


def test_focus_on_an_unknown_agent_is_refused(db_conn: psycopg.Connection) -> None:
    with gateway_test_client() as client:
        response = client.post(
            "/api/attention/focus", json={"client_id": "tab-unknown", "agent_id": 987654321}
        )
    assert response.status_code == 404
    assert _focus_rows(db_conn, "tab-unknown") == []


def test_dashboard_reports_the_windows_switches(db_conn: psycopg.Connection) -> None:
    first, second = create_agent(db_conn), create_agent(db_conn)
    db_conn.commit()
    at = NOW
    with (
        gateway_test_process(now=lambda: at) as process,
        gateway_test_client(process=process) as client,
    ):
        for agent_id in (first, second, first):
            at += timedelta(seconds=1)
            assert (
                client.post(
                    "/api/attention/focus", json={"client_id": "tab-dash", "agent_id": agent_id}
                ).status_code
                == 204
            )
        at += timedelta(seconds=1)
        response = client.get("/api/stats/dashboard", params={"hours": 1})
    assert response.status_code == 200
    attention = response.json()["attention"]
    assert attention["switches"] >= 2
    assert attention["looks"] >= 2
    assert attention["quiet_seconds"] is None


def _attention_notes(conn: psycopg.Connection, agent_id: int) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT kind, source FROM inbound_messages WHERE agent_id = %s ORDER BY id", (agent_id,)
    ).fetchall()
    return [(row[0], row[1]) for row in rows]


def test_a_message_past_quota_reaches_the_agent_behind_one_reminder(
    db_conn: psycopg.Connection,
) -> None:
    other = create_agent(db_conn)
    db_conn.commit()
    at = NOW
    fields = {"attention_max_switches_5h": 1}
    with (
        gateway_test_process(fields=fields, now=lambda: at) as process,
        gateway_test_client(process=process) as client,
    ):
        agent_id = spawn_via_http(client, {}).json()["id"]
        for target in (other, agent_id, other, agent_id):
            at += timedelta(seconds=1)
            assert (
                client.post(
                    "/api/attention/focus", json={"client_id": "tab-q", "agent_id": target}
                ).status_code
                == 204
            )
        at += timedelta(seconds=1)
        for text in ("first", "second"):
            response = client.post(
                f"/api/agents/{agent_id}/messages", json={"content": text, "source": "user"}
            )
            assert response.status_code == 201, response.text
    rows = db_conn.execute(
        "SELECT kind, source, content, payload FROM inbound_messages "
        "WHERE agent_id = %s AND kind IN ('chat', 'system_note') ORDER BY id",
        (agent_id,),
    ).fetchall()
    shapes = [
        (kind, source, content if kind == "chat" else None) for kind, source, content, _ in rows
    ]
    assert shapes[-3:] == [
        ("system_note", REMINDER_SOURCE, None),
        ("chat", "user", "first"),
        ("chat", "user", "second"),
    ]
    note_payload = rows[-3][3]
    assert note_payload["note_tag"] == NoteTag.ATTENTION.value
    assert note_payload["attention_reasons"] == ["switches_5h"]


@pytest.mark.parametrize(
    ("timezone", "at", "expect_note"),
    [
        (None, datetime(2026, 12, 5, 8, 30, tzinfo=UTC), False),
        ("Asia/Shanghai", datetime(2026, 12, 5, 8, 30, tzinfo=UTC), False),
        ("Asia/Shanghai", datetime(2026, 12, 5, 0, 30, tzinfo=UTC), False),
        ("Asia/Shanghai", NOW, True),
    ],
)
def test_a_quiet_note_uses_only_the_explicit_zone_and_the_injected_clock(
    db_conn: psycopg.Connection, timezone: str | None, at: datetime, expect_note: bool
) -> None:
    fields = {} if timezone is None else {"timezone": timezone}
    with (
        gateway_test_process(fields=fields, now=lambda: at) as process,
        gateway_test_client(process=process) as client,
    ):
        agent_id = spawn_via_http(client, {}).json()["id"]
        for content in ("First", "Second"):
            response = client.post(
                f"/api/agents/{agent_id}/messages", json={"content": content, "source": "user"}
            )
            assert response.status_code == 201, response.text
    chats = [("chat", "user"), ("chat", "user")]
    expected = [("system_note", REMINDER_SOURCE), *chats] if expect_note else chats
    assert _attention_notes(db_conn, agent_id) == expected


def test_concurrent_same_key_chats_commit_one_quiet_note(db_conn: psycopg.Connection) -> None:
    fields = {"timezone": "Asia/Shanghai"}
    with (
        gateway_test_process(fields=fields, now=lambda: NOW) as process,
        gateway_test_client(process=process) as client,
    ):
        agent_id = int(spawn_via_http(client, {}).json()["id"])
        ready = Barrier(2)

        def deliver(_attempt: int) -> int:
            ready.wait(timeout=5)
            response = client.post(
                f"/api/agents/{agent_id}/messages",
                headers={"Idempotency-Key": "quiet-retry", "Idempotency-Scope": "principal-v1"},
                json={"content": "same message", "source": "user"},
            )
            assert response.status_code == 201, response.text
            return int(response.json()["inbound_id"])

        with ThreadPoolExecutor(max_workers=2) as requests:
            first, second = requests.map(deliver, range(2))

    assert first == second
    assert _attention_notes(db_conn, agent_id) == [
        ("system_note", REMINDER_SOURCE),
        ("chat", "user"),
    ]


def test_reminders_switched_off_write_no_note(db_conn: psycopg.Connection) -> None:
    other = create_agent(db_conn)
    db_conn.commit()
    with gateway_test_client(
        fields={"attention_max_switches_5h": 1, "attention_reminders_enabled": False}
    ) as client:
        agent_id = spawn_via_http(client, {}).json()["id"]
        for target in (other, agent_id, other, agent_id):
            client.post("/api/attention/focus", json={"client_id": "tab-off", "agent_id": target})
        response = client.post(
            f"/api/agents/{agent_id}/messages", json={"content": "hello", "source": "user"}
        )
    assert response.status_code == 201
    sources = [source for _kind, source in _attention_notes(db_conn, agent_id)]
    assert REMINDER_SOURCE not in sources
