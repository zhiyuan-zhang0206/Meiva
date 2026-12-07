from __future__ import annotations

import asyncio
from hashlib import sha256
from uuid import UUID, uuid4

import psycopg
import pytest

from base.agents.runtime_events.live_drafts import (
    RuntimeDraftSnapshot,
    clear_live_drafts,
    write_live_drafts,
)
from base.api_contracts.runtime_event import ActiveDraftBlock
from base.events.live.bus import EventBus
from gateway.agents.history.runtime_timeline import draft_visible
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.events.test_questions_endpoint import seed_agent

pytestmark = pytest.mark.usefixtures("gateway_data_plane")


def _seed_running_turn_with_unassigned_block(
    db_conn: psycopg.Connection,
) -> tuple[int, UUID, UUID, UUID, UUID, UUID]:
    agent = seed_agent(db_conn, status="running")
    ctx, open_turn, fenced_block, unassigned_block, draft_block = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id, seq, harness, source_start, switched_by) "
            "VALUES (%s, 0, 'antigravity', 0, 'birth')",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id, epoch, context_id, last_seq, active) "
            "VALUES (%s, 0, %s, 3, true)",
            (agent, ctx),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id, seq, epoch, context_id, kind, source_key, "
            "semantic_digest, turn_id, provenance, visible, quote_eligible, started_at, ended_at) "
            "VALUES (%s, 1, 0, %s, 'turn_opened', %s, %s, %s, 'host', false, false, "
            "'2026-12-04T05:00:00.000Z', '2026-12-04T05:00:00.000Z')",
            (agent, ctx, sha256(b"open-1").digest(), sha256(b"open-1").digest(), open_turn),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id, seq, epoch, context_id, kind, source_key, "
            "semantic_digest, turn_id, block_id, provenance, visible, quote_eligible, "
            "started_at, ended_at) VALUES (%s, 2, 0, %s, 'reply', %s, %s, %s, %s, 'provider', "
            "true, false, '2026-12-04T05:00:00.200Z', '2026-12-04T05:00:00.400Z')",
            (
                agent,
                ctx,
                sha256(b"fenced-2").digest(),
                sha256(b"fenced-2").digest(),
                open_turn,
                fenced_block,
            ),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id, seq, epoch, context_id, kind, source_key, "
            "semantic_digest, turn_id, block_id, provenance, visible, quote_eligible) "
            "VALUES (%s, 3, 0, %s, 'tool_call', %s, %s, NULL, %s, 'provider', true, false)",
            (
                agent,
                ctx,
                sha256(b"unassigned-3").digest(),
                sha256(b"unassigned-3").digest(),
                unassigned_block,
            ),
        )
    return agent, ctx, open_turn, fenced_block, unassigned_block, draft_block


def test_turn_fence_includes_unassigned_committed_blocks_after_turn_opened(
    db_conn: psycopg.Connection,
    event_bus: EventBus,
) -> None:
    agent, ctx, open_turn, fenced_block, unassigned_block, draft_block = (
        _seed_running_turn_with_unassigned_block(db_conn)
    )
    snapshot = RuntimeDraftSnapshot(
        epoch=0,
        context_id=str(ctx),
        turn_id=str(open_turn),
        blocks=(
            ActiveDraftBlock(
                turn_id=str(open_turn),
                block_id=str(unassigned_block),
                kind="tool_call",
                delta_seq="1",
                text="run_command",
                done=True,
                started_at="2026-12-04T05:00:01.000Z",
                ended_at="2026-12-04T05:00:02.000Z",
            ),
            ActiveDraftBlock(
                turn_id=str(open_turn),
                block_id=str(draft_block),
                kind="reply",
                delta_seq="1",
                text="still streaming",
                done=False,
                started_at="2026-12-04T05:00:02.000Z",
                ended_at=None,
            ),
        ),
    )
    assert asyncio.run(write_live_drafts(event_bus, agent, snapshot))
    try:
        with gateway_test_client() as client:
            resp = client.get(f"/api/agents/{agent}/timeline/v2")
            assert resp.is_success, resp.text
            body = resp.json()
            assert body["fence"] == [str(fenced_block), str(unassigned_block)]
            assert [b["block_id"] for b in body["active_drafts"]] == [str(draft_block)]
    finally:
        _ = asyncio.run(clear_live_drafts(event_bus, agent))


def test_gateway_draft_visible_hides_committed_kind_without_hiding_streaming_tool_result() -> None:
    stamp = "2026-12-07T04:00:00.000Z"
    tool_call_draft = ActiveDraftBlock(
        turn_id="turn-1",
        block_id="blk-1",
        kind="tool_call",
        delta_seq="1",
        text="run_command",
        started_at=stamp,
        ended_at=stamp,
        done=True,
    )
    tool_result_draft = ActiveDraftBlock(
        turn_id="turn-1",
        block_id="blk-1",
        kind="tool_result",
        delta_seq="1",
        text="running",
        started_at=stamp,
        ended_at=None,
        done=False,
    )
    committed = {("blk-1", "tool_call")}
    assert not draft_visible(tool_call_draft, set(), has_fenced=False, committed=committed)
    assert draft_visible(tool_result_draft, set(), has_fenced=False, committed=committed)
