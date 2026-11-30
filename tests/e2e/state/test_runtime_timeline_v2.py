from collections.abc import Callable
from uuid import uuid4

import psycopg
import pytest
from playwright.sync_api import Request

from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import key_bytes
from base.config import settings
from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX
from base.sessions.tests.poll_until import poll_until
from scripts.verify.scripted_reply import REPLY_TEXT
from tests.e2e._credentials import gateway_get, gateway_post
from tests.e2e.fixture_environment import E2EEnv


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_native_timeline_catches_up_when_final_redis_hint_is_lost(
    e2e_env: E2EEnv, agent_host_proc: Callable[[], None]
) -> None:
    agent, page = e2e_env.agent_id, e2e_env.page
    context = uuid4()
    history = f"{e2e_env.gateway_url}/api/agents/{agent}/timeline/v2"
    with psycopg.connect(settings.data_plane.db_url) as conn:
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
            "VALUES (%s,0,'meiva','birth') ON CONFLICT DO NOTHING",
            (agent,),
        )
        _ = conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) VALUES (%s,0,%s,true)",
            (agent, context),
        )

    page.goto(e2e_env.agent_url)
    page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
    page.fill('[data-testid="composer-input"]', "What is 1+2?")
    page.click('[data-testid="composer-send"]')
    page.wait_for_selector(f"text={REPLY_TEXT}", timeout=45_000)
    _assert_native_usage_settled(agent)

    public = gateway_get(history, timeout=5).json()
    assert public["route"] == "v2"
    assert any(item["kind"] == "reply" for item in public["items"])
    reply = next(
        item
        for item in public["items"]
        if item["kind"] == "reply" and item.get("body", {}).get("text") == REPLY_TEXT
    )
    assert key_bytes(reply["source_key"])
    key = source_key(agent, "test-probe", "lost-hint", "history_gap")
    with (
        page.expect_request(
            lambda request: "/timeline/v2?after_seq=" in request.url, timeout=10_000
        ),
        psycopg.connect(settings.data_plane.db_url) as conn,
    ):
        _ = conn.execute(
            """
            INSERT INTO agent_runtime_events
                (agent_id,seq,epoch,context_id,kind,source_key,semantic_digest,provenance,visible,
                 quote_eligible,fact_code)
            SELECT agent_id,last_seq+1,epoch,context_id,'history_gap',%s,%s,'host',true,false,2
            FROM agent_runtime_streams WHERE agent_id=%s
            """,
            (key_bytes(key), bytes(32), agent),
        )
        _ = conn.execute(
            "UPDATE agent_runtime_streams SET last_seq=last_seq+1 WHERE agent_id=%s", (agent,)
        )
    page.wait_for_selector(f'[data-item-id="{key}"]', timeout=10_000)

    older = gateway_get(history + f"?before_seq={reply['seq']}&limit=1", timeout=5).json()
    assert int(older["scanned_through"]) < int(reply["seq"])
    around = gateway_get(history + f"?around_seq={reply['seq']}&limit=1", timeout=5).json()
    assert around["items"][0]["source_key"] == reply["source_key"]
    agent_host_proc()
    legacy = history.removesuffix("/v2")
    assert REPLY_TEXT in gateway_get(legacy, timeout=5).text
    message = f"{e2e_env.gateway_url}/api/agents/{agent}/messages"
    _assert_quote(message, reply["source_key"], reply["seq"])
    with page.expect_request(lambda request: "/timeline/v2?after_seq=" in request.url):
        old_client_send = gateway_post(
            message, json={"source": "user", "content": "Legacy writer input"}, timeout=5
        )
    assert old_client_send.status_code == 201, old_client_send.text
    page.wait_for_selector("text=Legacy writer input", timeout=45_000)
    agent_host_proc()
    page.reload()
    page.wait_for_selector("text=Legacy writer input", timeout=45_000)
    preserved = gateway_get(history + f"?around_seq={reply['seq']}&limit=1", timeout=5).json()
    assert preserved["items"][0]["source_key"] == reply["source_key"]
    _assert_legacy_input_indexed(history, reply["seq"])


def _assert_native_usage_settled(agent: int) -> None:
    def settled() -> tuple[bool, object]:
        with psycopg.connect(settings.data_plane.db_url) as conn:
            current = conn.execute(
                """
                SELECT c.last_no, c.contiguous_acked, count(l.call_id)
                FROM agent_runtime_effect_cursors c
                JOIN agent_runtime_effects e USING (agent_id, kind)
                LEFT JOIN llm_usage_ledger l ON l.call_id=e.business_key AND l.agent_id=e.agent_id
                WHERE c.agent_id=%s AND c.kind='usage'
                GROUP BY c.last_no,c.contiguous_acked
                """,
                (agent,),
            ).fetchone()
        return current == (2, 2, 2), current

    poll_until(
        settled,
        timeout=45,
        interval=0.2,
        what="two Native checkpoint calls acked by the usage worker",
    )


def _assert_quote(message: str, key: str, seq: str) -> None:
    forged = gateway_post(
        message,
        json={
            "source": "user",
            "content": "Follow-up",
            "quote_v2": {
                "source_key": key,
                "seq": seq,
                "selection": "not in the reply",
            },
        },
        timeout=5,
    )
    assert forged.status_code == 422
    accepted = gateway_post(
        message,
        json={
            "source": "user",
            "content": "Follow-up",
            "quote_v2": {
                "source_key": key,
                "seq": seq,
                "selection": REPLY_TEXT,
            },
        },
        timeout=5,
    )
    assert accepted.status_code == 201, accepted.text


def _assert_legacy_input_indexed(history: str, seq: str) -> None:
    tail = gateway_get(history + f"?after_seq={seq}", timeout=5).json()
    assert int(tail["head_seq"]) > int(seq)
    assert any(
        item["kind"] == "input" and item["body"] and item["body"]["text"] == "Legacy writer input"
        for item in tail["items"]
    )


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_browser_uses_v1_when_timeline_index_is_absent(e2e_env: E2EEnv) -> None:
    page = e2e_env.page
    history = f"{e2e_env.gateway_url}/api/agents/{e2e_env.agent_id}/timeline"
    with psycopg.connect(settings.data_plane.db_url) as conn:
        _ = conn.execute("DELETE FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,))
        _ = conn.execute("ALTER TABLE agent_runtime_streams RENAME TO fixture_runtime_streams")
    try:
        assert gateway_get(history + "/v2", timeout=5).json() == {
            "route": "legacy",
            "legacy_route": f"/api/agents/{e2e_env.agent_id}/timeline",
        }
        event_streams: list[str] = []

        def collect_stream(request: Request) -> None:
            if "/api/stream?" in request.url or "/api/system" in request.url:
                event_streams.append(request.url)

        page.on("request", collect_stream)
        page.goto(e2e_env.agent_url)
        page.wait_for_selector('[data-testid="sse-ready"]', state="attached", timeout=15_000)
        page.fill('[data-testid="composer-input"]', "What is 1+2?")
        page.click('[data-testid="composer-send"]')
        page.wait_for_selector(f"text={REPLY_TEXT}", timeout=45_000)
        assert REPLY_TEXT in gateway_get(history, timeout=5).text
        assert event_streams and all("timeline=2" not in stream for stream in event_streams)
    finally:
        with psycopg.connect(settings.data_plane.db_url) as conn:
            _ = conn.execute("ALTER TABLE fixture_runtime_streams RENAME TO agent_runtime_streams")
            _ = conn.execute(
                "INSERT INTO schema_migrations(name) VALUES (%s)", (RUNTIME_TIMELINE_INDEX,)
            )
