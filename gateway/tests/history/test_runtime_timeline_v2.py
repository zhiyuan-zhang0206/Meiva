from uuid import uuid4

import psycopg
import pytest

from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.model import key_bytes
from base.events.live.bus import EventBus
from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.events.test_questions_endpoint import seed_agent

pytestmark = pytest.mark.usefixtures("gateway_data_plane")


def test_existing_agent_without_stream_has_empty_v2_page(db_conn: psycopg.Connection) -> None:
    agent = seed_agent(db_conn)
    path = f"/api/agents/{agent}/timeline/v2"
    with gateway_test_client() as client:
        response = client.get(path)
        assert response.status_code == 200
        page = response.json()
        assert page["items"] == []
        assert page["active_epoch"] is None
        assert page["active_context_id"] is None
        assert page["older_before_seq"] is None
        assert client.get(path + "?epoch=previous").json()["items"] == []
        assert client.get(path + "?after_seq=00").status_code == 422
        assert client.get(path + "?after_seq=9223372036854775808").status_code == 422
        assert client.get(path.removesuffix("/v2")).status_code == 404
        assert client.get(f"/api/agents/{agent + 1000}/timeline/v2").status_code == 404


def test_active_timeline_scans_hidden_events_and_resets_outside_floor(
    db_conn: psycopg.Connection,
) -> None:
    agent = seed_agent(db_conn)
    context = uuid4()
    hidden_key = key_bytes(source_key(agent, "source", "hidden", "gap"))
    visible_key = key_bytes(source_key(agent, "source", "visible", "gap"))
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
                "semantic_digest,provenance,visible,quote_eligible,fact_code,started_at,ended_at) "
                "VALUES (%s,%s,0,%s,'history_gap',%s,%s,'host',%s,false,1,"
                "'2026-12-04T05:00:00.000Z','2026-12-04T05:00:00.000Z')",
                (agent, seq, context, key, bytes(32), visible),
            )
    path = f"/api/agents/{agent}/timeline/v2"
    with gateway_test_client() as client:
        reset = client.get(path + "?after_seq=0").json()
        assert reset["reset_window"] and reset["retention_floor"] == str(head - 2)
        assert "phase" not in reset and "server_now" in reset
        assert reset["active_turn_started_at"] is None
        hidden = client.get(path + f"?after_seq={head - 2}&limit=1").json()
        assert hidden["items"] == [] and hidden["scanned_through"] == str(head - 1)
        visible = client.get(path + f"?after_seq={head - 1}").json()
        assert visible["head_seq"] == str(head)
        assert visible["items"][0]["body"] == {"type": "history_gap", "reason": "expired"}
        assert visible["items"][0]["started_at"] == "2026-12-04T05:00:00.000Z"
        assert visible["items"][0]["ended_at"] == "2026-12-04T05:00:00.000Z"


def test_previous_epoch_pages_only_the_preceding_retained_epoch(
    db_conn: psycopg.Connection,
) -> None:
    agent = seed_agent(db_conn)
    context = uuid4()
    with db_conn.transaction():
        for epoch in (0, 2, 5):
            _ = db_conn.execute(
                "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by,ended_at) "
                "VALUES (%s,%s,'meiva','backfill',CASE WHEN %s=5 THEN NULL ELSE clock_timestamp() END) "
                "ON CONFLICT (agent_id,seq) DO UPDATE SET ended_at=EXCLUDED.ended_at",
                (agent, epoch, epoch),
            )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq,retention_floor) "
            "VALUES (%s,5,%s,true,7,2)",
            (agent, context),
        )
        for seq, epoch in enumerate((0, 2, 2, 2, 2, 5, 5), start=1):
            key = key_bytes(source_key(agent, "source", str(seq), "gap"))
            _ = db_conn.execute(
                "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
                "semantic_digest,provenance,visible,quote_eligible,fact_code) "
                "VALUES (%s,%s,%s,%s,'history_gap',%s,%s,'host',true,false,1)",
                (agent, seq, epoch, context, key, bytes(32)),
            )
    path = f"/api/agents/{agent}/timeline/v2"
    with gateway_test_client() as client:
        for selectors in (
            "epoch=unknown",
            "epoch=previous&after_seq=5",
            "epoch=previous&around_seq=4",
        ):
            assert client.get(f"{path}?{selectors}").status_code == 422

        page = client.get(path + "?epoch=previous&limit=2").json()
        assert [(item["seq"], item["epoch"]) for item in page["items"]] == [("4", 2), ("5", 2)]
        assert (page["active_epoch"], page["head_seq"], page["scanned_through"]) == (5, "7", "5")
        cursor = page["older_before_seq"]
        assert cursor == "4"
        older = client.get(f"{path}?epoch=previous&before_seq={cursor}").json()
        assert [item["seq"] for item in older["items"]] == ["3"]
        assert older["older_before_seq"] is None
        assert client.get(path + "?epoch=previous&before_seq=3").json()["items"] == []
        assert [item["seq"] for item in client.get(path + "?limit=2").json()["items"]] == ["6", "7"]

        with db_conn.transaction():
            _ = db_conn.execute(
                "DELETE FROM agent_runtime_events WHERE agent_id=%s AND epoch=2", (agent,)
            )
        empty = client.get(path + "?epoch=previous").json()
        assert empty["items"] == [] and empty["older_before_seq"] is None


def test_input_body_omits_missing_and_scoped_send_ids() -> None:
    from base.agents.history.timeline_item import TimelineItem
    from base.api_contracts.idempotency import chat_message_key
    from base.api_contracts.runtime_event import RuntimeEventKind
    from gateway.agents.history.runtime_timeline import event_body

    item = TimelineItem(item_id="1.0", kind="inbound_chat", source="user", payload="same text")
    legacy = event_body(RuntimeEventKind.INPUT, item).model_dump()
    assert "browser_send_id" not in legacy

    key = chat_message_key("web-send:12472d5b-4ba3-4f7c-bfea-9df9f203ff95")
    invalid = item.model_copy(update={"browser_send_id": key})
    assert event_body(RuntimeEventKind.INPUT, invalid).model_dump() == legacy


def test_event_body_projects_all_five_metadata_groups_without_rendered_overlay() -> None:
    from base.agents.history.timeline_item import TimelineItem
    from base.api_contracts.runtime_event import (
        ImageDimensions,
        Quote,
        RuntimeAttachmentBody,
        RuntimeCompactBody,
        RuntimeEventKind,
        RuntimeInputBody,
        RuntimeReasoningBody,
        RuntimeReplyBody,
        RuntimeTextBody,
        RuntimeToolCallBody,
        RuntimeToolResultBody,
        SdkCall,
        TimelineUploadFile,
    )
    from gateway.agents.history.runtime_timeline import TimelinePage, event_body

    assert "rendered" not in TimelinePage.model_fields

    quote = Quote(
        source_agent_id=7,
        source_item_id="key-src",
        author="Agent",
        created_at="2026-12-01T00:00:00Z",
        text="quoted text",
        source_seq="12",
    )
    upload = TimelineUploadFile(
        name="notes.pdf",
        size=1024,
        content_type="application/pdf",
        url="/api/agents/1/uploads/abc/0",
    )
    dims = [ImageDimensions(width=640, height=480), None]
    input_body = event_body(
        RuntimeEventKind.INPUT,
        TimelineItem(
            item_id="1.0",
            kind="inbound_chat",
            source="user",
            inbound_id=99,
            browser_send_id="web-send:12472d5b-4ba3-4f7c-bfea-9df9f203ff95",
            payload="Check this",
            created_at="2026-12-01T01:00:00Z",
            quote=quote,
            images=["/img/1.png", "/img/2.png"],
            image_dimensions=dims,
            files=[upload],
        ),
    )
    assert input_body == RuntimeInputBody(
        text="Check this",
        created_at="2026-12-01T01:00:00Z",
        source="user",
        inbound_id=99,
        browser_send_id="web-send:12472d5b-4ba3-4f7c-bfea-9df9f203ff95",
        quote=quote,
        images=["/img/1.png", "/img/2.png"],
        image_dimensions=dims,
        files=[upload],
    )

    native_reply = event_body(
        RuntimeEventKind.REPLY,
        TimelineItem(
            item_id="2.1",
            kind="agent_chat",
            payload="Hidden status",
            created_at="2026-12-01T01:00:01Z",
            user_facing=False,
            source_message_id="msg-42",
            source_block_idx=1,
            activity_pending=True,
        ),
    )
    assert native_reply == RuntimeReplyBody(
        text="Hidden status",
        created_at="2026-12-01T01:00:01Z",
        user_facing=False,
        publication_key="assistant:msg-42:0.1",
        activity_pending=True,
    )

    reasoning = event_body(
        RuntimeEventKind.REASONING,
        TimelineItem(
            item_id="2.0",
            kind="agent_reasoning",
            payload="Think",
            measured_duration_ms=420,
            reasoning_tokens=128,
        ),
    )
    assert reasoning == RuntimeReasoningBody(text="Think", reasoning_tokens=128)

    tool_call = event_body(
        RuntimeEventKind.TOOL_CALL,
        TimelineItem(
            item_id="2.2",
            kind="agent_code",
            source="Bash",
            payload="echo hi",
            activity_pending=True,
            sdk_calls=[SdkCall(method="Bash", count=1)],
        ),
    )
    assert tool_call == RuntimeToolCallBody(
        text="echo hi",
        source="Bash",
        activity_pending=True,
        sdk_calls=[SdkCall(method="Bash", count=1)],
    )

    tool_result = event_body(
        RuntimeEventKind.TOOL_RESULT,
        TimelineItem(item_id="3.0", kind="code_output", payload="hi\n", measured_duration_ms=85),
    )
    assert tool_result == RuntimeToolResultBody(text="hi\n")

    attach = event_body(
        RuntimeEventKind.ATTACHMENT,
        TimelineItem(
            item_id="4.0",
            kind="attach",
            payload="Attached images",
            images=["data:image/png;base64,a"],
            image_dimensions=[ImageDimensions(width=100, height=50)],
            image_captions=["[1] chart.png"],
        ),
    )
    assert attach == RuntimeAttachmentBody(
        text="Attached images",
        images=["data:image/png;base64,a"],
        image_dimensions=[ImageDimensions(width=100, height=50)],
        image_captions=["[1] chart.png"],
    )

    compact_summary = event_body(
        RuntimeEventKind.COMPACT,
        TimelineItem(
            item_id="5.0",
            kind="inbound_compact_summary",
            payload="Summary",
            compact_id="cmp-1",
        ),
    )
    assert compact_summary == RuntimeCompactBody(
        text="Summary", compact_id="cmp-1", compact_kind="summary"
    )

    compact_request = event_body(
        RuntimeEventKind.COMPACT,
        TimelineItem(
            item_id="6.0",
            kind="inbound_compact_request",
            payload="Request summary",
            compact_id="cmp-2",
        ),
    )
    assert compact_request == RuntimeCompactBody(
        text="Request summary", compact_id="cmp-2", compact_kind="request"
    )

    standing = event_body(
        RuntimeEventKind.STANDING_NOTE,
        TimelineItem(
            item_id="0.1",
            kind="system_marker",
            source="agent_id",
            payload="Agent #1",
            show_timestamp=False,
        ),
    )
    assert standing == RuntimeTextBody(text="Agent #1", source="agent_id", show_timestamp=False)


def test_cross_compaction_pagination_walks_older_contexts_and_deduplicates_standing_heads(
    db_conn: psycopg.Connection,
) -> None:
    agent = seed_agent(db_conn)
    ctx1, ctx2, ctx3 = uuid4(), uuid4(), uuid4()

    def _insert_event(
        seq: int,
        ctx: object,
        kind: str,
        *,
        visible: bool = True,
        fact_code: int | None = None,
        member_from: int | None = None,
        member_to: int | None = None,
    ) -> None:
        key = key_bytes(source_key(agent, "cross-compact", f"ev-{seq}", kind))
        db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,"
            "semantic_digest,provenance,visible,quote_eligible,fact_code,member_from,member_to,"
            "started_at,ended_at) "
            "VALUES (%s,%s,0,%s,%s,%s,%s,'host',%s,false,%s,%s,%s,"
            "'2026-12-04T05:00:00.000Z','2026-12-04T05:00:00.000Z')",
            (agent, seq, ctx, kind, key, bytes(32), visible, fact_code, member_from, member_to),
        )

    with db_conn.transaction():
        db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) VALUES (%s,0,'meiva','birth') "
            "ON CONFLICT DO NOTHING",
            (agent,),
        )
        db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq,retention_floor) "
            "VALUES (%s,0,%s,true,11,0)",
            (agent, ctx3),
        )
        _insert_event(1, ctx1, "prompt")
        _insert_event(2, ctx1, "standing_note")
        _insert_event(3, ctx1, "history_gap", fact_code=0)
        _insert_event(4, ctx1, "history_gap", fact_code=1)
        _insert_event(5, ctx2, "prompt")
        _insert_event(6, ctx2, "standing_note")
        _insert_event(7, ctx2, "context_membership", visible=False, member_from=4, member_to=4)
        _insert_event(8, ctx2, "history_gap", fact_code=2)
        _insert_event(9, ctx3, "context_membership", visible=False, member_from=5, member_to=6)
        _insert_event(10, ctx3, "fault", fact_code=0)
        _insert_event(11, ctx3, "history_gap", fact_code=0)

    path = f"/api/agents/{agent}/timeline/v2"
    with gateway_test_client() as client:
        collected: list[dict[str, object]] = []
        before: str | None = None
        while True:
            query = f"?limit=3&before_seq={before}" if before is not None else "?limit=3"
            resp = client.get(path + query)
            assert resp.is_success, resp.text
            payload = resp.json()
            assert "rendered" not in payload
            assert payload["active_context_id"] == str(ctx3)
            collected = [*payload["items"], *collected]
            before = payload["older_before_seq"]
            if before is None:
                break

    seqs = [int(str(item["seq"])) for item in collected]
    assert seqs == [3, 4, 5, 6, 8, 10, 11]
    assert len({item["source_key"] for item in collected}) == len(collected)


def test_runtime_timeline_v2_hydrates_active_drafts_and_respects_fence(
    db_conn: psycopg.Connection,
    event_bus: EventBus,
) -> None:
    import asyncio
    from hashlib import sha256

    from base.agents.runtime_events.live_drafts import (
        RuntimeDraftSnapshot,
        clear_live_drafts,
        write_live_drafts,
    )
    from base.api_contracts.runtime_event import ActiveDraftBlock

    agent = seed_agent(db_conn, status="running")
    ctx = uuid4()
    turn = uuid4()
    fenced_block = uuid4()
    open_block = uuid4()
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id, seq, harness, source_start, switched_by) "
            "VALUES (%s, 0, 'antigravity', 0, 'birth')",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id, epoch, context_id, last_seq, active) "
            "VALUES (%s, 0, %s, 1, true)",
            (agent, ctx),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id, seq, epoch, context_id, kind, source_key, "
            "semantic_digest, turn_id, provenance, visible, quote_eligible, started_at, ended_at) "
            "VALUES (%s, 1, 0, %s, 'turn_opened', %s, %s, %s, 'host', false, false, "
            "'2026-12-04T05:00:00.000Z', '2026-12-04T05:00:00.000Z')",
            (agent, ctx, sha256(b"turn-open").digest(), sha256(b"turn-open").digest(), turn),
        )

    snapshot = RuntimeDraftSnapshot(
        epoch=0,
        context_id=str(ctx),
        turn_id=str(turn),
        blocks=(
            ActiveDraftBlock(
                turn_id=str(turn),
                block_id="live_input_88",
                kind="input",
                delta_seq="1",
                text="Mid-turn reload prompt",
                done=True,
                started_at="2026-12-04T05:00:00.000Z",
                ended_at="2026-12-04T05:00:00.000Z",
                source="user",
                inbound_id=88,
                browser_send_id="web-send:12472d5b-4ba3-4f7c-bfea-9df9f203ff95",
            ),
            ActiveDraftBlock(
                turn_id=str(turn),
                block_id=str(fenced_block),
                kind="tool_call",
                delta_seq="1",
                text="ls -la",
                done=True,
                started_at="2026-12-04T05:00:00.000Z",
                ended_at="2026-12-04T05:00:01.000Z",
                source="run_command",
            ),
            ActiveDraftBlock(
                turn_id=str(turn),
                block_id=str(open_block),
                kind="tool_result",
                delta_seq="1",
                text="running...",
                done=False,
                started_at="2026-12-04T05:00:01.000Z",
                ended_at=None,
            ),
        ),
    )
    assert asyncio.run(write_live_drafts(event_bus, agent, snapshot))
    try:
        path = f"/api/agents/{agent}/timeline/v2"
        with gateway_test_client() as client:
            resp = client.get(path)
            assert resp.is_success, resp.text
            body = resp.json()
            assert body["active_turn_id"] == str(turn)
            assert body["active_turn_started_at"] == "2026-12-04T05:00:00.000Z"
            assert "phase" not in body
            assert body["active_drafts"][0]["browser_send_id"] == (
                "web-send:12472d5b-4ba3-4f7c-bfea-9df9f203ff95"
            )
            assert [b["block_id"] for b in body["active_drafts"]] == [
                "live_input_88",
                str(fenced_block),
                str(open_block),
            ]
            with db_conn.transaction():
                _ = db_conn.execute(
                    "UPDATE agent_runtime_streams SET last_seq=2 WHERE agent_id=%s", (agent,)
                )
                _ = db_conn.execute(
                    "INSERT INTO agent_runtime_events(agent_id, seq, epoch, context_id, kind, "
                    "source_key, semantic_digest, turn_id, block_id, provenance, visible, quote_eligible, "
                    "started_at, ended_at) "
                    "VALUES (%s, 2, 0, %s, 'tool_call', %s, %s, %s, %s, 'provider', true, false, "
                    "'2026-12-04T05:00:00.000Z', '2026-12-04T05:00:01.000Z')",
                    (
                        agent,
                        ctx,
                        sha256(b"tool-confirmed").digest(),
                        sha256(b"tool-confirmed").digest(),
                        turn,
                        fenced_block,
                    ),
                )
            resp2 = client.get(path)
            assert resp2.is_success, resp2.text
            body2 = resp2.json()
            assert [b["block_id"] for b in body2["active_drafts"]] == [str(open_block)]
    finally:
        _ = asyncio.run(clear_live_drafts(event_bus, agent))


@pytest.mark.parametrize("mode", ["prefix", "naive", "sdk"])
def test_runtime_timeline_page_exposes_agent_delivery_mode(
    db_conn: psycopg.Connection,
    mode: str,
) -> None:
    agent = seed_agent(db_conn)
    context = uuid4()
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agents_meta SET birth_config = jsonb_build_object('user_delivery_mode', %s::text) "
            "WHERE id = %s",
            (mode, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) VALUES (%s,0,'meiva','birth') "
            "ON CONFLICT DO NOTHING",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq,retention_floor) "
            "VALUES (%s,0,%s,true,0,0)",
            (agent, context),
        )
    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{agent}/timeline/v2")
        assert resp.is_success, resp.text
        assert resp.json()["delivery_mode"] == mode


def _seed_unclosed_turn_stream(
    db_conn: psycopg.Connection, *, status: str
) -> tuple[int, object, object, object, object]:
    from hashlib import sha256

    agent = seed_agent(db_conn, status=status)
    ctx, open_turn, other_turn = uuid4(), uuid4(), uuid4()
    fenced_block = uuid4()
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
            (agent, ctx, sha256(b"idle-open").digest(), sha256(b"idle-open").digest(), open_turn),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id, seq, epoch, context_id, kind, source_key, "
            "semantic_digest, turn_id, provenance, visible, quote_eligible, started_at, ended_at) "
            "VALUES (%s, 2, 0, %s, 'turn_ended', %s, %s, %s, 'host', false, false, "
            "'2026-12-04T05:00:00.500Z', '2026-12-04T05:00:00.500Z')",
            (agent, ctx, sha256(b"other-end").digest(), sha256(b"other-end").digest(), other_turn),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events(agent_id, seq, epoch, context_id, kind, source_key, "
            "semantic_digest, turn_id, block_id, provenance, visible, quote_eligible, "
            "started_at, ended_at) "
            "VALUES (%s, 3, 0, %s, 'tool_call', %s, %s, %s, %s, 'provider', true, false, "
            "'2026-12-04T05:00:00.000Z', '2026-12-04T05:00:01.000Z')",
            (
                agent,
                ctx,
                sha256(b"idle-tool").digest(),
                sha256(b"idle-tool").digest(),
                open_turn,
                fenced_block,
            ),
        )
    return agent, ctx, open_turn, fenced_block, uuid4()


def test_server_now_is_read_after_loading_drafts(db_conn: psycopg.Connection) -> None:
    from datetime import UTC, datetime, timedelta

    from base.agents.runtime_events.live_drafts import live_drafts_key
    from base.clock import SYSTEM_TIMERS
    from base.clock.tests.seeded_rng import seeded_rng
    from base.events.live.bus import event_bus_config_from_settings
    from base.events.live.tests.fakes import async_redis_factory
    from gateway.tests.auth.gateway_config import gateway_test_app, gateway_test_process

    agent, *_ = _seed_unclosed_turn_stream(db_conn, status="running")
    start = datetime(2026, 12, 4, 5, tzinfo=UTC)
    now = start

    class DraftClient:
        async def get(self, key: str) -> None:
            nonlocal now
            assert key == live_drafts_key(agent)
            now += timedelta(milliseconds=350)

        async def aclose(self) -> None:
            return None

    bus = EventBus(
        event_bus_config_from_settings(),
        rng=seeded_rng(),
        timers=SYSTEM_TIMERS,
        open_async_redis=async_redis_factory(DraftClient),
    )
    with gateway_test_process(now=lambda: now) as process:
        app = gateway_test_app(process=process)
        with gateway_test_client(app) as client:
            original = app.state.bus
            app.state.bus = bus
            try:
                path = f"/api/agents/{agent}/timeline/v2"
                first = client.get(path)
                second = client.get(path)
                assert first.json()["server_now"] == "2026-12-04T05:00:00.350Z"
                assert second.json()["server_now"] == "2026-12-04T05:00:00.700Z"
            finally:
                app.state.bus = original


def test_runtime_event_time_constraint_allows_only_pairs(db_conn: psycopg.Connection) -> None:
    agent, *_ = _seed_unclosed_turn_stream(db_conn, status="idling")
    with pytest.raises(psycopg.errors.CheckViolation), db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_runtime_events SET ended_at=NULL WHERE agent_id=%s AND seq=3",
            (agent,),
        )
    with pytest.raises(psycopg.errors.CheckViolation), db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_runtime_events SET ended_at=started_at-'1ms'::interval "
            "WHERE agent_id=%s AND seq=3",
            (agent,),
        )
    with db_conn.transaction():
        _ = db_conn.execute(
            "UPDATE agent_runtime_events SET started_at=NULL, ended_at=NULL "
            "WHERE agent_id=%s AND seq=3",
            (agent,),
        )
    with gateway_test_client() as client:
        items = client.get(f"/api/agents/{agent}/timeline/v2").json()["items"]
        event = next(item for item in items if item["seq"] == "3")
        assert event["started_at"] is event["ended_at"] is None


def test_idle_agent_with_unclosed_turn_reports_idle_without_active_drafts(
    db_conn: psycopg.Connection,
    event_bus: EventBus,
) -> None:
    import asyncio

    from base.agents.runtime_events import reader
    from base.agents.runtime_events.live_drafts import (
        RuntimeDraftSnapshot,
        clear_live_drafts,
        write_live_drafts,
    )
    from base.api_contracts.runtime_event import ActiveDraftBlock

    agent, ctx, open_turn, _fenced_block, draft_block = _seed_unclosed_turn_stream(
        db_conn, status="idling"
    )
    snapshot = RuntimeDraftSnapshot(
        epoch=0,
        context_id=str(ctx),
        turn_id=str(open_turn),
        blocks=(
            ActiveDraftBlock(
                turn_id=str(open_turn),
                block_id=str(draft_block),
                kind="reply",
                delta_seq="1",
                text="stale draft",
                done=False,
                started_at="2026-12-04T05:00:01.000Z",
                ended_at=None,
            ),
        ),
    )
    assert asyncio.run(write_live_drafts(event_bus, agent, snapshot))
    try:
        stream = reader.active_stream(db_conn, agent)
        assert stream is not None
        assert reader.turn_state(db_conn, agent, stream) == (None, None)

        with gateway_test_client() as client:
            resp = client.get(f"/api/agents/{agent}/timeline/v2")
            assert resp.is_success, resp.text
            body = resp.json()
            assert "phase" not in body
            assert (
                body["active_turn_id"],
                body["active_turn_started_at"],
                body["fence"],
                body["active_drafts"],
            ) == (
                None,
                None,
                [],
                [],
            )
    finally:
        _ = asyncio.run(clear_live_drafts(event_bus, agent))


def test_running_agent_with_unclosed_turn_preserves_turn_fence_and_drafts(
    db_conn: psycopg.Connection,
    event_bus: EventBus,
) -> None:
    import asyncio
    from datetime import UTC, datetime

    from base.agents.runtime_events import reader
    from base.agents.runtime_events.live_drafts import (
        RuntimeDraftSnapshot,
        clear_live_drafts,
        write_live_drafts,
    )
    from base.api_contracts.runtime_event import ActiveDraftBlock

    agent, ctx, open_turn, fenced_block, draft_block = _seed_unclosed_turn_stream(
        db_conn, status="running"
    )
    snapshot = RuntimeDraftSnapshot(
        epoch=0,
        context_id=str(ctx),
        turn_id=str(open_turn),
        blocks=(
            ActiveDraftBlock(
                turn_id=str(open_turn),
                block_id=str(draft_block),
                kind="reply",
                delta_seq="1",
                text="live draft",
                done=False,
                started_at="2026-12-04T05:00:01.000Z",
                ended_at=None,
            ),
        ),
    )
    assert asyncio.run(write_live_drafts(event_bus, agent, snapshot))
    try:
        stream = reader.active_stream(db_conn, agent)
        assert stream is not None
        assert reader.turn_state(db_conn, agent, stream) == (
            open_turn,
            datetime(2026, 12, 4, 5, 0, tzinfo=UTC),
        )

        with gateway_test_client() as client:
            resp = client.get(f"/api/agents/{agent}/timeline/v2")
            assert resp.is_success, resp.text
            body = resp.json()
            assert "phase" not in body
            assert (
                body["active_turn_id"],
                body["active_turn_started_at"],
                body["fence"],
            ) == (
                str(open_turn),
                "2026-12-04T05:00:00.000Z",
                [str(fenced_block)],
            )
            assert [b["block_id"] for b in body["active_drafts"]] == [str(draft_block)]
    finally:
        _ = asyncio.run(clear_live_drafts(event_bus, agent))
