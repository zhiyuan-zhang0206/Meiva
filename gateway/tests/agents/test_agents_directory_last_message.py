from __future__ import annotations

import json
from dataclasses import asdict

import psycopg
import pytest

from base.api_contracts.agent_contract import Harness, harness_capabilities
from gateway.tests.auth.gateway_config import gateway_test_client, spawn_via_http
from gateway.tests.support.openapi_document.document import openapi_document

_DIRECTORY_CARD_KEYS = frozenset(
    {
        "agent_id",
        "display_to_user",
        "active_schedules_count",
        "active_shells_count",
        "active_workers_count",
        "spawner",
        "fork_source_agent_id",
        "status",
        "harness",
        "capabilities",
        "spawned_at",
        "last_active_at",
        "last_inbound_at",
        "label",
        "machine",
        "supports_vision",
        "llm_model",
        "reasoning_effort",
        "liveness_state",
        "has_pending_question",
        "has_unread_user_messages",
        "observation",
        "availability",
        "harness_exit_code",
        "harness_exit_at",
        "permanent_reject_streak",
        "last_permanent_reject_reason",
    }
)


class TestList:
    @pytest.mark.usefixtures("gateway_local_runner")
    def test_get_agents_returns_page_with_status_and_lineage(
        self, db_conn: psycopg.Connection
    ) -> None:
        with gateway_test_client() as client:
            a_id = spawn_via_http(client, {}).json()["id"]
            child = spawn_via_http(
                client,
                {
                    "spawner": f"agent:{a_id}",
                    "config": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
                },
            )
            b_id = child.json()["id"]
            with db_conn.cursor() as cur:
                cur.execute("UPDATE agents_meta SET status = 'idling' WHERE id = %s", (b_id,))
            db_conn.commit()
            resp = client.get("/api/agents")
        assert resp.status_code == 200
        page = resp.json()
        assert page["next_cursor"] is None
        rows = page["agents"]
        assert len(rows) == 2
        assert set(rows[0]) == _DIRECTORY_CARD_KEYS
        assert rows[0]["observation"]["runtime_owner"] == "unknown"
        assert (rows[0]["permanent_reject_streak"], rows[0]["last_permanent_reject_reason"]) == (
            0,
            None,
        )
        by_id = {r["agent_id"]: r for r in rows}
        assert by_id[a_id]["status"] == "idling"
        assert by_id[a_id]["spawner"] == "user"
        assert by_id[b_id]["status"] == "idling"
        assert by_id[b_id]["spawner"] == f"agent:{a_id}"
        assert by_id[a_id]["label"] is None
        assert by_id[b_id]["label"] is None

    @pytest.mark.usefixtures("gateway_local_runner")
    def test_directory_normalizes_legacy_rows_and_filters_visibility(
        self,
        db_conn: psycopg.Connection,
    ) -> None:
        with gateway_test_client() as client:
            live_id = spawn_via_http(client, {}).json()["id"]
            hidden_id = spawn_via_http(client, {}).json()["id"]
            with db_conn.cursor() as cur:
                cur.execute(
                    "UPDATE agents_meta SET display_to_user = FALSE WHERE id = %s",
                    (hidden_id,),
                )
            db_conn.commit()

            rows = client.get("/api/agents").json()["agents"]
            visible_rows = client.get("/api/agents", params={"display_to_user": "true"}).json()[
                "agents"
            ]
            hidden_rows = client.get("/api/agents", params={"display_to_user": "false"}).json()[
                "agents"
            ]
        assert {row["agent_id"] for row in rows} == {live_id, hidden_id}
        assert {row["status"] for row in rows} == {"idling"}
        assert [row["agent_id"] for row in visible_rows] == [live_id]
        assert [row["agent_id"] for row in hidden_rows] == [hidden_id]
        assert hidden_rows[0]["status"] == "idling"

    def test_get_agents_rejects_invalid_visibility(self) -> None:
        with gateway_test_client() as client:
            response = client.get("/api/agents", params={"display_to_user": "future"})
        assert response.status_code == 422

    @pytest.mark.parametrize("harness", [Harness.MEIVA, Harness.CLAUDE_CODE, Harness.CODEX])
    def test_directory_cards_omit_detail_only_fields(
        self, db_conn: psycopg.Connection, harness: Harness
    ) -> None:
        from base.db.tests.identity_rows import create_agent

        agent_id = create_agent(db_conn)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status, harness, permanent_reject_streak, "
                "last_permanent_reject_reason) VALUES (%s, 'user', 'idling', %s, 1, 'billing')",
                (agent_id, harness.value),
            )
        db_conn.commit()
        with gateway_test_client() as client:
            response = client.get("/api/agents")
            detail = client.get(f"/api/agents/{agent_id}")

        assert response.status_code == 200
        row = response.json()["agents"][0]
        assert set(row) == _DIRECTORY_CARD_KEYS
        assert row["harness"] == harness.value
        assert row["status"] == "idling"
        assert row["permanent_reject_streak"] == 1
        assert row["last_permanent_reject_reason"] == "billing"
        assert row["observation"]["runtime_owner"] == "unknown"
        assert row["observation"]["machine_probe_at"] is None
        assert row["observation"]["machine_probe_valid_until"] is None
        assert detail.status_code == 200
        assert detail.json()["harness"] == harness.value
        assert "fork_source_checkpoint_id" in detail.json()
        assert "last_probe_at" in detail.json()

    @pytest.mark.parametrize(
        "harness",
        [Harness.MEIVA, Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY],
    )
    def test_directory_and_detail_expose_harness_capabilities(
        self, db_conn: psycopg.Connection, harness: Harness
    ) -> None:
        from base.db.tests.identity_rows import create_agent

        agent_id = create_agent(db_conn)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status, harness) "
                "VALUES (%s, 'user', 'idling', %s)",
                (agent_id, harness.value),
            )
        db_conn.commit()
        with gateway_test_client() as client:
            row = client.get("/api/agents").json()["agents"][0]
            detail = client.get(f"/api/agents/{agent_id}").json()

        expected = asdict(harness_capabilities(harness))
        assert row["capabilities"] == expected
        assert detail["capabilities"] == expected

    @pytest.mark.usefixtures("gateway_local_runner")
    def test_directory_page_search_and_cursor(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            ids = [spawn_via_http(client, {}).json()["id"] for _ in range(4)]
            for agent_id in ids:
                client.patch(f"/api/agents/{agent_id}", json={"label": "alpha worker"})
            client.patch(f"/api/agents/{ids[2]}", json={"label": "unrelated"})
            first = client.get("/api/agents", params={"query": "alpha", "limit": 2}).json()
            second = client.get(
                "/api/agents",
                params={
                    "query": "alpha",
                    "limit": 2,
                    "before_id": first["next_cursor"],
                },
            ).json()
        assert [row["agent_id"] for row in first["agents"]] == [ids[3], ids[1]]
        assert first["next_cursor"] == ids[1]
        assert [row["agent_id"] for row in second["agents"]] == [ids[0]]
        assert second["next_cursor"] is None

    @pytest.mark.parametrize(
        "params",
        [
            {"limit": 0},
            {"limit": 201},
            {"before_id": 0},
            {"query": "x" * 201},
        ],
    )
    def test_directory_rejects_invalid_page_bounds(self, params: dict[str, str | int]) -> None:
        with gateway_test_client() as client:
            response = client.get("/api/agents", params=params)
        assert response.status_code == 422

    def test_directory_has_one_card_contract(self) -> None:
        operation = openapi_document().paths["/api/agents"].get
        assert operation is not None
        assert {parameter.name for parameter in operation.parameters} == {
            "query",
            "before_id",
            "limit",
            "display_to_user",
        }

    @pytest.mark.usefixtures("gateway_local_runner")
    def test_get_agents_joins_thread_label(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            a_id = spawn_via_http(client, {}).json()["id"]
            client.patch(f"/api/agents/{a_id}", json={"label": "\u6211\u7684 agent"})
            resp = client.get("/api/agents")
        assert resp.status_code == 200
        by_id = {r["agent_id"]: r for r in resp.json()["agents"]}
        assert by_id[a_id]["label"] == "\u6211\u7684 agent"

    @pytest.mark.usefixtures("gateway_local_runner")
    def test_get_single_agent_returns_label(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            a_id = spawn_via_http(client, {}).json()["id"]
            client.patch(f"/api/agents/{a_id}", json={"label": "single-x"})
            resp = client.get(f"/api/agents/{a_id}")
        assert resp.status_code == 200
        assert resp.json()["label"] == "single-x"

    @pytest.mark.usefixtures("gateway_local_runner")
    def test_get_agents_returns_machine_column(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            a_id = spawn_via_http(client, {}).json()["id"]
            with db_conn.cursor() as cur:
                cur.execute("UPDATE agents_meta SET machine = 'test-host' WHERE id = %s", (a_id,))
            db_conn.commit()
            list_resp = client.get("/api/agents")
            single_resp = client.get(f"/api/agents/{a_id}")
        assert list_resp.status_code == 200
        assert single_resp.status_code == 200
        list_row = next(r for r in list_resp.json()["agents"] if r["agent_id"] == a_id)
        assert list_row["machine"] == "test-host"
        assert single_resp.json()["machine"] == "test-host"

    def test_get_agents_empty_returns_page_without_cursor(
        self,
        db_conn: psycopg.Connection,
    ) -> None:
        with gateway_test_client() as client:
            resp = client.get("/api/agents")
        assert resp.status_code == 200
        assert resp.json() == {"agents": [], "next_cursor": None}


class TestGetLastMessage:
    def test_any_agent_can_query_unrelated_agent(self, db_conn: psycopg.Connection) -> None:
        from base.db.tests.identity_rows import create_agent

        agent_a = create_agent(db_conn)
        agent_b = create_agent(db_conn)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status, last_message_text) "
                "VALUES (%s, 'test', 'running', %s)",
                (agent_a, "hello from agent A"),
            )
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status) VALUES (%s, 'test', 'running')",
                (agent_b,),
            )
        db_conn.commit()

        with gateway_test_client() as client:
            resp = client.get(
                f"/api/agents/{agent_a}/last-message",
                params={"caller": f"agent:{agent_b}"},
            )
        assert resp.status_code == 200
        assert resp.json()["text"] == "hello from agent A"

    @pytest.mark.parametrize("isolation_column", ["config_overlay", "birth_config"])
    def test_eval_isolated_caller_is_denied(
        self, db_conn: psycopg.Connection, isolation_column: str
    ) -> None:
        from base.db.tests.identity_rows import create_agent

        target_id = create_agent(db_conn)
        caller_id = create_agent(db_conn)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status, last_message_text) "
                "VALUES (%s, 'test', 'running', %s)",
                (target_id, "source result"),
            )
            if isolation_column == "config_overlay":
                cur.execute(
                    "INSERT INTO agents_meta (id, spawner, status, config_overlay) "
                    "VALUES (%s, 'test', 'running', %s::jsonb)",
                    (caller_id, json.dumps({"eval_isolation": True})),
                )
            else:
                cur.execute(
                    "INSERT INTO agents_meta (id, spawner, status, birth_config) "
                    "VALUES (%s, 'test', 'running', %s::jsonb)",
                    (caller_id, json.dumps({"eval_isolation": True})),
                )
        db_conn.commit()

        with gateway_test_client() as client:
            resp = client.get(
                f"/api/agents/{target_id}/last-message",
                params={"caller": f"agent:{caller_id}"},
            )

        assert resp.status_code == 403
        assert "eval-isolated" in resp.json()["detail"]

    def test_none_for_agent_without_ai_message(self, db_conn: psycopg.Connection) -> None:
        from base.db.tests.identity_rows import create_agent

        agent_id = create_agent(db_conn)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status) VALUES (%s, 'test', 'running')",
                (agent_id,),
            )
        db_conn.commit()

        with gateway_test_client() as client:
            resp = client.get(
                f"/api/agents/{agent_id}/last-message",
                params={"caller": "agent:99999"},
            )
        assert resp.status_code == 200
        assert resp.json()["text"] is None

    def test_returns_last_message_text_from_column(self, db_conn: psycopg.Connection) -> None:
        from base.db.tests.identity_rows import create_agent

        agent_id = create_agent(db_conn)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status, last_message_text) "
                "VALUES (%s, 'test', 'running', %s)",
                (agent_id, "hello from column"),
            )
        db_conn.commit()

        with gateway_test_client() as client:
            resp = client.get(
                f"/api/agents/{agent_id}/last-message",
                params={"caller": "agent:99999"},
            )
        assert resp.status_code == 200
        assert resp.json()["text"] == "hello from column"

    def test_last_message_text_survives_without_checkpoint(
        self, db_conn: psycopg.Connection
    ) -> None:
        from base.db.tests.identity_rows import create_agent

        agent_id = create_agent(db_conn)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status, last_message_text) "
                "VALUES (%s, 'test', 'running', %s)",
                (agent_id, "pre-compact message"),
            )
        db_conn.commit()

        with gateway_test_client() as client:
            resp = client.get(
                f"/api/agents/{agent_id}/last-message",
                params={"caller": "agent:99999"},
            )
        assert resp.status_code == 200
        assert resp.json()["text"] == "pre-compact message"

    def test_empty_text_reads_as_none(self, db_conn: psycopg.Connection) -> None:
        from base.db.tests.identity_rows import create_agent

        agent_id = create_agent(db_conn)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agents_meta (id, spawner, status, last_message_text) "
                "VALUES (%s, 'test', 'running', '')",
                (agent_id,),
            )
        db_conn.commit()

        with gateway_test_client() as client:
            resp = client.get(
                f"/api/agents/{agent_id}/last-message",
                params={"caller": "agent:99999"},
            )
        assert resp.status_code == 200
        assert resp.json()["text"] is None

    def test_404_for_nonexistent_agent(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            resp = client.get(
                "/api/agents/99999/last-message",
                params={"caller": "agent:1"},
            )
        assert resp.status_code == 404
