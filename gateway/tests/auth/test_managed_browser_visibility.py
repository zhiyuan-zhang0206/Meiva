from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from base.agents.inbox.chat_delivery import insert_chat_inbound_in_transaction
from base.agents.messages.inbound_provenance import RUNNER_SESSION_FACT, InboundProvenance
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config import get_field, set_field, settings
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.host.db_authority import delivery, ledger, model
from base.host.db_authority.tests.generation import seed_write_generation as seed_write_generation
from base.host.net.auth import bearer_header, cookie_name
from base.paths.tests.homes import point_home
from gateway.agents.questions.resolve import resolve_once
from gateway.tests.auth.gateway_auth import LOGIN_PASSWORD
from gateway.tests.auth.gateway_config import (
    anonymous_gateway_client,
    spawn_via_http,
)
from gateway.tests.support.live_events.recorder import recording_live_events
from gateway.tests.support.runner_ops.ops_stub import launched, runner_ops

_HUMAN_SECRET = "managed-browser-visibility-human-" + "h" * 24


def _active_tokens(home: Path) -> model.GenerationSecret:
    return ledger.read_secret(home, delivery.active_generation(home))


@pytest.fixture
def managed_gateway_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seed_write_generation: Callable[[Path], Any],
) -> Iterator[Path]:
    home = (tmp_path / "gateway").resolve()
    home.mkdir(mode=0o700)
    seed_write_generation(home)
    (home / ".env").write_text(
        f"MEIVA_DB_URL={settings.data_plane.db_url}\nMEIVA_REDIS_URL={settings.data_plane.redis_url}\n"
    )
    point_home(monkeypatch, home)
    prior_secret = get_field("cluster_secret")
    set_field("cluster_secret", _HUMAN_SECRET)
    try:
        yield home
    finally:
        set_field("cluster_secret", prior_secret)


def _seed_hidden_agent(conn: psycopg.Connection, *, machine: str) -> int:
    agent_id = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta (id, status, machine, display_to_user) VALUES (%s, 'idling', %s, FALSE)",
        (agent_id, machine),
    )
    conn.commit()
    return agent_id


def _seed_open_question(conn: psycopg.Connection, agent_id: int) -> int:
    row = conn.execute(
        "INSERT INTO agent_questions (agent_id, title, content, question) "
        "VALUES (%s, 'Confirm', 'Proceed?', '{\"type\": \"text\"}'::jsonb) RETURNING id",
        (agent_id,),
    ).fetchone()
    assert row is not None
    conn.commit()
    return int(row[0])


def _is_visible(conn: psycopg.Connection, agent_id: int) -> bool:
    row = conn.execute(
        "SELECT display_to_user FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone()
    assert row is not None
    return bool(row[0])


def _runner_session_headers(client: TestClient, runner_token: str) -> dict[str, str]:
    login = client.post("/api/auth/login", json={"password": runner_token})
    assert login.status_code == 200, login.text
    cookie = login.cookies[cookie_name()]
    client.cookies.clear()
    return {"Cookie": f"{cookie_name()}={cookie}"}


def _bus_of(client: TestClient) -> EventBus:
    app = cast(FastAPI, client.app)
    return cast(EventBus, app.state.bus)


def test_managed_browser_session_promotes_chat_interrupt_and_question_answers(
    managed_gateway_home: Path,
    db_conn: psycopg.Connection,
    machine_identity: MachineIdentityReader,
) -> None:
    runner_token = _active_tokens(managed_gateway_home).api.runner
    with (
        runner_ops(db_conn, machine_identity.name(), {"spawn-launch": launched}) as ops,
        anonymous_gateway_client(machine=machine_identity) as client,
    ):
        headers = _runner_session_headers(client, runner_token)
        bus = _bus_of(client)

        chat_agent = _seed_hidden_agent(db_conn, machine=ops.name)
        with recording_live_events(bus) as live:
            resp = client.post(
                f"/api/agents/{chat_agent}/messages",
                headers=headers,
                json={"content": "hello from managed browser", "source": "user"},
            )
            assert resp.status_code == 201, resp.text
            assert _is_visible(db_conn, chat_agent)
            events = live.settle("agent_updated", 1)
            assert any(e.payload.get("agent_id") == chat_agent for e in events)
        verified_by = db_conn.execute(
            "SELECT source_verified_by FROM inbound_messages WHERE agent_id = %s ORDER BY id DESC LIMIT 1",
            (chat_agent,),
        ).fetchone()
        assert verified_by == (RUNNER_SESSION_FACT,)

        for interrupt_message in (None, "stop and look"):
            interrupt_agent = _seed_hidden_agent(db_conn, machine=ops.name)
            with recording_live_events(bus) as live:
                resp = client.post(
                    f"/api/agents/{interrupt_agent}/interrupt",
                    headers=headers,
                    json={"source": "user", "message": interrupt_message},
                )
                assert resp.status_code == 200, resp.text
                assert _is_visible(db_conn, interrupt_agent)
                events = live.settle("agent_updated", 1)
                assert any(e.payload.get("agent_id") == interrupt_agent for e in events)

        ask_agent = _seed_hidden_agent(db_conn, machine=ops.name)
        question_id = _seed_open_question(db_conn, ask_agent)
        with recording_live_events(bus) as live:
            resp = client.post(
                f"/api/keyed/v1/agents/{ask_agent}/questions/answers",
                headers={
                    **headers,
                    "Idempotency-Key": "managed-browser-answer-1",
                    "Idempotency-Scope": "principal-v1",
                },
                json={
                    "expected_ids": [question_id],
                    "results": [{"id": question_id, "reply": "yes"}],
                },
            )
            assert resp.status_code == 201, resp.text
            assert _is_visible(db_conn, ask_agent)
            events = live.settle("agent_updated", 1)
            assert any(e.payload.get("agent_id") == ask_agent for e in events)


def test_managed_browser_session_defaults_spawn_visible_and_keeps_auth_boundary(
    managed_gateway_home: Path,
    db_conn: psycopg.Connection,
    machine_identity: MachineIdentityReader,
) -> None:
    runner_token = _active_tokens(managed_gateway_home).api.runner
    with (
        runner_ops(db_conn, machine_identity.name(), {"spawn-launch": launched}),
        anonymous_gateway_client(machine=machine_identity) as client,
    ):
        headers = _runner_session_headers(client, runner_token)

        spawn_resp = spawn_via_http(client, {}, headers=headers)
        assert spawn_resp.status_code == 201, spawn_resp.text
        spawned_id = int(spawn_resp.json()["id"])
        assert _is_visible(db_conn, spawned_id)

        assert (
            client.put(
                "/api/auth/password",
                json={"password": LOGIN_PASSWORD},
                headers=headers,
            ).status_code
            == 403
        )
        assert client.post("/api/auth/login-ticket", headers=headers).status_code == 403


def test_machine_token_and_agent_token_do_not_promote_or_default_visible(
    managed_gateway_home: Path,
    db_conn: psycopg.Connection,
    machine_identity: MachineIdentityReader,
) -> None:
    runner_token = _active_tokens(managed_gateway_home).api.runner
    machine_headers = bearer_header(runner_token)
    with (
        runner_ops(db_conn, machine_identity.name(), {"spawn-launch": launched}) as ops,
        anonymous_gateway_client(machine=machine_identity) as client,
    ):
        chat_agent = _seed_hidden_agent(db_conn, machine=ops.name)
        resp = client.post(
            f"/api/agents/{chat_agent}/messages",
            headers=machine_headers,
            json={"content": "machine chat", "source": "user"},
        )
        assert resp.status_code == 201, resp.text
        assert not _is_visible(db_conn, chat_agent)

        for interrupt_message in (None, "machine stop"):
            interrupt_agent = _seed_hidden_agent(db_conn, machine=ops.name)
            resp = client.post(
                f"/api/agents/{interrupt_agent}/interrupt",
                headers=machine_headers,
                json={"source": "user", "message": interrupt_message},
            )
            assert resp.status_code == 200, resp.text
            assert not _is_visible(db_conn, interrupt_agent)

        ask_agent = _seed_hidden_agent(db_conn, machine=ops.name)
        question_id = _seed_open_question(db_conn, ask_agent)
        resp = client.post(
            f"/api/keyed/v1/agents/{ask_agent}/questions/answers",
            headers={
                **machine_headers,
                "Idempotency-Key": "machine-token-answer-1",
                "Idempotency-Scope": "principal-v1",
            },
            json={
                "expected_ids": [question_id],
                "results": [{"id": question_id, "reply": "no"}],
            },
        )
        assert resp.status_code == 201, resp.text
        assert not _is_visible(db_conn, ask_agent)

        spawn_resp = spawn_via_http(client, {}, headers=machine_headers)
        assert spawn_resp.status_code == 201, spawn_resp.text
        spawned_id = int(spawn_resp.json()["id"])
        assert not _is_visible(db_conn, spawned_id)

        agent_provenance = InboundProvenance(f"agent_token:{spawned_id}", "http")
        receipt, _ = insert_chat_inbound_in_transaction(
            db_conn,
            agent_id=spawned_id,
            content="agent asserted user",
            source="user",
            payload=None,
            client_message_id=None,
            provenance=agent_provenance,
        )
        assert not receipt.visibility_promoted
        db_conn.commit()
        assert not _is_visible(db_conn, spawned_id)

        pool = client.app.state.db_pool
        resolved, _ = resolve_once(
            pool,
            f"/api/keyed/v1/agents/{spawned_id}/questions/answers",
            "agent-token-answer-key",
            {"expected_ids": [], "results": []},
            spawned_id,
            "system:question-reply",
            lambda _conn: "reply",
            agent_provenance,
        )
        assert resolved.get("visibility_promoted") is not True
        assert not _is_visible(db_conn, spawned_id)
