import httpx
import psycopg
import pytest

import meiva
from meiva.tests.fixtures.pin_agent import pin_agent

pytestmark = pytest.mark.usefixtures("sdk_model_owner", "gateway_local_runner")


def _inbound_rows(conn: psycopg.Connection, agent_id: int) -> list[tuple[str, str, str]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT content, kind, source FROM inbound_messages WHERE agent_id = %s ORDER BY id",
            (agent_id,),
        )
        return [(r[0], r[1], r[2]) for r in cur.fetchall()]


def _spawn_self() -> int:
    aid = meiva.agents.spawn(
        config_overlay={"llm_model": "deepseek-flash", "reasoning_effort": "max"}
    )
    pin_agent(aid)
    return aid


class TestSelfRestart:
    def test_rejects_incompatible_effort_without_overlay_or_inbound(
        self, db_conn: psycopg.Connection, gateway_client: httpx.Client
    ) -> None:
        aid = meiva.agents.spawn(
            config_overlay={"llm_model": "deepseek-flash", "reasoning_effort": "max"},
        )
        pin_agent(aid)
        rejected = gateway_client.post(
            f"/api/agents/{aid}/restart",
            json={
                "source": f"agent:{aid}",
                "at_turn_end": True,
                "message": "effort test",
                "config_overlay": {"reasoning_effort": "low"},
            },
        )
        assert rejected.is_client_error
        assert "unsupported reasoning effort" in rejected.text
        assert db_conn.execute(
            "SELECT config_overlay FROM agents_meta WHERE id=%s", (aid,)
        ).fetchone() == ({"llm_model": "deepseek-flash", "reasoning_effort": "max"},)
        assert not _inbound_rows(db_conn, aid)

    def test_model_and_effort_change_is_queued_until_turn_end(
        self, db_conn: psycopg.Connection, gateway_client: httpx.Client
    ) -> None:
        aid = meiva.agents.spawn(
            config_overlay={"llm_model": "gpt-5.6-sol", "reasoning_effort": "low"},
        )
        pin_agent(aid)
        overlay: dict[str, object] = {"llm_model": "deepseek-flash", "reasoning_effort": "max"}
        db_conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (aid,))
        db_conn.commit()
        accepted = gateway_client.post(
            f"/api/agents/{aid}/restart",
            json={
                "source": f"agent:{aid}",
                "at_turn_end": True,
                "message": "model change",
                "config_overlay": overlay,
            },
        )
        assert accepted.json() == {"status": "enqueued"}
        assert db_conn.execute(
            "SELECT config_overlay FROM agents_meta WHERE id=%s", (aid,)
        ).fetchone() == ({"llm_model": "gpt-5.6-sol", "reasoning_effort": "low"},)
        assert db_conn.execute(
            "SELECT status, payload->'restart_transition'->'config_overlay' FROM inbound_messages "
            "WHERE agent_id=%s AND kind='restart'",
            (aid,),
        ).fetchone() == ("pending", overlay)
        assert _inbound_rows(db_conn, aid) == [("model change", "restart", "self")]

    def test_restart_inserts_inbound(
        self, db_conn: psycopg.Connection, gateway_client: httpx.Client
    ):
        aid = _spawn_self()
        accepted = gateway_client.post(
            f"/api/agents/{aid}/restart",
            json={"source": f"agent:{aid}", "at_turn_end": True, "message": "restart self"},
        )
        assert accepted.json() == {"status": "enqueued"}
        rows = _inbound_rows(db_conn, aid)
        assert any(r[1] == "restart" and r[2] == "self" for r in rows)
