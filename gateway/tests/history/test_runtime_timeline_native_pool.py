from dataclasses import replace
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.runtime_events.model import key_bytes
from base.api_contracts.runtime_event import RuntimeInputBody
from gateway.agents.history.runtime_timeline import NativeTimelineAppState, TimelinePage
from gateway.http.config import app_state_as
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.events.test_questions_endpoint import seed_agent

pytestmark = pytest.mark.usefixtures("gateway_data_plane")


def seed_checkpoint_page(conn: psycopg.Connection, db_url: str, *, groups: int, size: int) -> int:
    agent = seed_agent(conn)
    context = uuid4()
    with conn.transaction(), PostgresSaver.from_conn_string(db_url) as saver:
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) VALUES (%s,0,'meiva','birth')",
            (agent,),
        )
        _ = conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq) "
            "VALUES (%s,0,%s,true,%s)",
            (agent, context, size),
        )
        for group in range(groups):
            seqs = range(group + 1, size + 1, groups)
            messages = [
                HumanMessage(id=f"msg-{seq}", content=f"checkpoint body {seq}") for seq in seqs
            ]
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = {"messages": messages}
            checkpoint["channel_versions"] = {"messages": str(group + 1)}
            _ = saver.put(
                {"configurable": {"thread_id": str(agent), "checkpoint_ns": ""}},
                checkpoint,
                {"source": "input", "step": group, "parents": {}},
                {"messages": str(group + 1)},
            )
            for pos, (seq, msg) in enumerate(zip(seqs, messages, strict=True)):
                key = key_bytes(source_key(agent, checkpoint["id"], str(seq), "input"))
                _ = conn.execute(
                    "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
                    "semantic_digest,provenance,visible,quote_eligible,checkpoint_id,start_pos,end_pos,"
                    "block_pos,anchor_digest) VALUES (%s,%s,0,%s,'input',%s,%s,'native',true,true,%s,%s,%s,0,%s)",
                    (
                        agent,
                        seq,
                        context,
                        key,
                        bytes(32),
                        checkpoint["id"],
                        pos,
                        len(messages),
                        bytes.fromhex(anchor_digest(msg.model_dump(mode="json"))),
                    ),
                )
    return agent


def test_checkpoint_body_reads_reuse_gateway_pool_and_verify_epoch(
    db_conn: psycopg.Connection, db_url: str
) -> None:
    agent = seed_checkpoint_page(db_conn, db_url, groups=12, size=24)
    path = f"/api/agents/{agent}/timeline/v2"
    with gateway_test_client() as client:
        pool = app_state_as(client.app, NativeTimelineAppState).native_timeline_reader.pool
        for _ in range(3):
            page = TimelinePage.model_validate(client.get(path).json())
            assert [str(item.seq) for item in page.items] == [str(i) for i in range(1, 25)]
            assert [
                item.body.text for item in page.items if isinstance(item.body, RuntimeInputBody)
            ] == [f"checkpoint body {i}" for i in range(1, 25)]
        stats = pool.get_stats()
        assert stats["requests_num"] == 36
        assert 1 <= stats["connections_num"] <= 4

        with db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE agent_runtime_events SET anchor_digest=%s WHERE agent_id=%s AND seq=1",
                (bytes(32), agent),
            )
        page = TimelinePage.model_validate(client.get(path).json())
        assert page.items[0].body_state == "revision_pending"
        assert page.items[0].body is None
        assert all(item.body_state == "available" for item in page.items[1:])

        with db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE agent_harness_epochs SET harness='codex' WHERE agent_id=%s AND seq=0",
                (agent,),
            )
        page = TimelinePage.model_validate(client.get(path).json())
        assert len(page.items) == 24
        assert all(
            item.body_state == "revision_pending" and item.body is None for item in page.items
        )
    assert pool.closed


def test_page_timeout_does_not_run_queued_checkpoint_reads(
    db_conn: psycopg.Connection, db_url: str
) -> None:
    agent = seed_checkpoint_page(db_conn, db_url, groups=12, size=12)
    path = f"/api/agents/{agent}/timeline/v2"
    with gateway_test_client() as client:
        state = app_state_as(client.app, NativeTimelineAppState)
        normal_config = state.gateway_config
        state.gateway_config = replace(normal_config, timeline_read_timeout_seconds=0.5)
        pool = state.native_timeline_reader.pool
        with db_conn.transaction():
            _ = db_conn.execute("LOCK TABLE checkpoints IN ACCESS EXCLUSIVE MODE")
            for _ in range(2):
                items = TimelinePage.model_validate(client.get(path).json()).items
                assert len(items) == 12
                assert all(item.body_state == "timeout" for item in items)
            assert pool.get_stats()["requests_num"] == 4

        deadline = monotonic() + 5
        while pool.get_stats()["pool_available"] < 4 and monotonic() < deadline:
            sleep(0.01)
        assert pool.get_stats()["pool_available"] == 4
        assert pool.get_stats()["requests_num"] == 4
        state.gateway_config = normal_config
        page = TimelinePage.model_validate(client.get(path).json())
        assert len(page.items) == 12
        assert all(item.body_state == "available" for item in page.items)
