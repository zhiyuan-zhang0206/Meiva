from uuid import uuid4

import psycopg
import pytest

from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import key_bytes
from base.config import settings
from scripts.verify.scripted_reply import REPLY_TEXT
from tests.e2e._credentials import gateway_get
from tests.e2e.fixture_environment import E2EEnv


@pytest.mark.scenario("tests.e2e.fakes.scenarios.message_flow:build")
def test_native_timeline_catches_up_when_final_redis_hint_is_lost(e2e_env: E2EEnv) -> None:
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

    public = gateway_get(history, timeout=5).json()
    assert public["route"] == "v2"
    assert any(item["kind"] == "reply" for item in public["items"])
    reply = next(item for item in public["items"] if item["kind"] == "reply")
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
