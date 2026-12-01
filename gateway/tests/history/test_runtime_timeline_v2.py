from uuid import uuid4

import psycopg
import pytest

from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import key_bytes
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.events.test_questions_endpoint import seed_agent

pytestmark = pytest.mark.usefixtures("gateway_data_plane")


def test_timeline_route_negotiates_old_schema_and_unpublished_stream(
    db_conn: psycopg.Connection,
) -> None:
    agent = seed_agent(db_conn)
    path = f"/api/agents/{agent}/timeline"
    with gateway_test_client() as client:
        old = client.get(path).json()
        assert client.get(path + "/v2").json() == {"route": "legacy", "legacy_route": path}
        assert client.get(path + "/v2?after_seq=00").status_code == 422
        assert client.get(path + "/v2?after_seq=9223372036854775808").status_code == 422
        assert client.get(path).json() == old
        assert client.get(f"/api/agents/{agent + 1000}/timeline/v2").status_code == 404


def test_active_timeline_scans_hidden_events_and_resets_outside_floor(
    db_conn: psycopg.Connection,
) -> None:
    agent = seed_agent(db_conn)
    context = uuid4()
    hidden_key = key_bytes(source_key(agent, "source", "hidden", "phase"))
    visible_key = key_bytes(source_key(agent, "source", "visible", "phase"))
    head = 2**53 + 1
    with db_conn.transaction():
        db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) VALUES (%s,0,'meiva','birth') "
            "ON CONFLICT DO NOTHING",
            (agent,),
        )
        db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq,retention_floor) "
            "VALUES (%s,0,%s,true,%s,%s)",
            (agent, context, head, head - 2),
        )
        for seq, key, visible in ((head - 1, hidden_key, False), (head, visible_key, True)):
            db_conn.execute(
                "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
                "semantic_digest,provenance,visible,quote_eligible,fact_code) "
                "VALUES (%s,%s,0,%s,'phase_changed',%s,%s,'host',%s,false,2)",
                (agent, seq, context, key, bytes(32), visible),
            )
    path = f"/api/agents/{agent}/timeline/v2"
    with gateway_test_client() as client:
        reset = client.get(path + "?after_seq=0").json()
        assert reset["reset_window"] and reset["retention_floor"] == str(head - 2)
        hidden = client.get(path + f"?after_seq={head - 2}&limit=1").json()
        assert hidden["items"] == [] and hidden["scanned_through"] == str(head - 1)
        visible = client.get(path + f"?after_seq={head - 1}").json()
        assert visible["head_seq"] == str(head)
        assert visible["items"][0]["body"] == {"type": "phase_changed", "phase": "idle"}


def test_old_schema_without_the_index_keeps_the_legacy_route(db_conn: psycopg.Connection) -> None:
    from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX

    agent = seed_agent(db_conn)
    path = f"/api/agents/{agent}/timeline"
    with db_conn.transaction():
        _ = db_conn.execute(
            "DELETE FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
        )
        _ = db_conn.execute("ALTER TABLE agent_runtime_streams RENAME TO fixture_runtime_streams")
    try:
        with gateway_test_client() as client:
            assert client.get(path + "/v2").json() == {"route": "legacy", "legacy_route": path}
            assert client.get(path).is_success
    finally:
        with db_conn.transaction():
            _ = db_conn.execute(
                "ALTER TABLE fixture_runtime_streams RENAME TO agent_runtime_streams"
            )
            _ = db_conn.execute(
                "INSERT INTO schema_migrations(name) VALUES (%s)", (RUNTIME_TIMELINE_INDEX,)
            )


def test_rendered_overlay_omitted_for_lossless_v2_text_and_kept_for_metadata() -> None:
    from base.agents.history.timeline_item import TimelineItem
    from base.api_contracts.runtime_event import (
        RuntimeBodyState,
        RuntimeEventKind,
        RuntimeEventV2,
        RuntimeProvenance,
        RuntimeTextBody,
    )
    from gateway.agents.history.runtime_timeline import needs_rendered_overlay

    key = source_key(1, "src", "item", "reply")
    plain_prompt = RuntimeEventV2(
        schema_version=2,
        agent_id=1,
        seq="1",
        epoch=0,
        context_id="ctx",
        kind=RuntimeEventKind.PROMPT,
        source_key=key,
        turn_id=None,
        block_id=None,
        provenance=RuntimeProvenance.NATIVE,
        body_state=RuntimeBodyState.AVAILABLE,
        body=RuntimeTextBody(text="System prompt"),
    )
    assert not needs_rendered_overlay(
        plain_prompt,
        TimelineItem(item_id="0.0", kind="system_prompt", payload="System prompt"),
    )

    plain_reply = plain_prompt.model_copy(
        update={"kind": RuntimeEventKind.REPLY, "body": RuntimeTextBody(text="Hello")}
    )
    assert not needs_rendered_overlay(
        plain_reply,
        TimelineItem(item_id="1.0", kind="agent_chat", payload="Hello", user_facing=True),
    )
    assert needs_rendered_overlay(
        plain_reply,
        TimelineItem(item_id="1.0", kind="agent_chat", payload="Hello", user_facing=False),
    )
    reasoning = plain_prompt.model_copy(
        update={"kind": RuntimeEventKind.REASONING, "body": RuntimeTextBody(text="Think")}
    )
    assert needs_rendered_overlay(
        reasoning,
        TimelineItem(item_id="1.0", kind="agent_reasoning", payload="Think", reasoning_ms=420),
    )
