import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

import psycopg
import pytest
from anyio.from_thread import BlockingPortal
from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.types import Message

from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.events.live.projection import (
    AgentSpawned,
    AgentUpdated,
    ChatDelta,
    TimelineDraft,
    TimelineHead,
)
from base.host.net.auth import cookie_name
from gateway.events.merged import get_merged_stream, merged_event_stream
from gateway.events.sse_frames import SseCadence
from gateway.events.timeline_heads import MAX_AGENTS_PER_STREAM, HeadReader, TimelineFeed
from gateway.http.auth.cluster_middleware import cluster_auth_middleware
from gateway.http.auth.router import AuthAppState
from gateway.http.auth.session_store import SessionStore
from gateway.http.config import GatewayConfig
from gateway.tests.auth.gateway_auth import LOGIN_PASSWORD, seed_login_password
from gateway.tests.auth.gateway_config import (
    anonymous_gateway_client,
    gateway_test_client,
    gateway_test_config,
)
from gateway.tests.events.sse_support import FakeRequest


async def test_probe_coalesces_overlapping_watchers() -> None:
    calls: list[list[int]] = []

    async def read(ids: list[int]) -> dict[int, int]:
        calls.append(ids)
        return {agent_id: 2**53 + agent_id for agent_id in ids}

    reader = HeadReader(read, timeout=1)
    async with reader.running():
        left, right = await asyncio.gather(reader.probe({1, 2}), reader.probe({2, 3}))
    assert calls == [[1, 2, 3]]
    assert left == {1: 2**53 + 1, 2: 2**53 + 2}
    assert right == {2: 2**53 + 2, 3: 2**53 + 3}


async def test_periodic_probe_repairs_lost_hint_and_never_rewinds() -> None:
    head = 8

    async def read(ids: list[int]) -> dict[int, int]:
        assert ids == [7]
        return {7: head}

    reader = HeadReader(read, timeout=1)
    feed = TimelineFeed({7}, reader, interval=0.02, monotonic=asyncio.get_running_loop().time)
    async with reader.running(), feed.running():
        assert await asyncio.wait_for(feed.frames.get(), 1) == [
            TimelineHead(agent_id=7, head_seq="8", freshness="fresh")
        ]
        feed.hint(TimelineHead(agent_id=7, head_seq="7", freshness="fresh"))
        assert feed.frames.empty()
        head = 10
        assert await asyncio.wait_for(feed.frames.get(), 1) == [
            TimelineHead(agent_id=7, head_seq="10", freshness="fresh")
        ]


async def test_redis_business_frames_cannot_postpone_committed_head() -> None:
    from contextlib import suppress

    from base.clock import SYSTEM_TIMERS
    from base.clock.tests.seeded_rng import seeded_rng
    from base.events.live.projection import AgentUpdated

    bus = EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS)
    head = 5
    sends = 0

    async def read(ids: list[int]) -> dict[int, int]:
        assert ids == [7]
        return {7: head}

    async def business() -> None:
        nonlocal head, sends
        event = AgentUpdated(agent_id=7).model_dump_json()
        while True:
            _ = await bus.publish_best_effort(event)
            sends += 1
            if sends == 10:
                head = 6
            await asyncio.sleep(0.005)

    reader = HeadReader(read, timeout=1)
    timeline = TimelineFeed(
        {7},
        reader,
        interval=0.03,
        monotonic=asyncio.get_running_loop().time,
    )
    async with (
        reader.running(),
        aclosing(
            merged_event_stream(
                bus,
                cast(Request, FakeRequest()),
                channels=("all",),
                agent_filter={7},
                throttle_rate=60,
                pending_limit=16,
                cadence=SseCadence(heartbeat_s=60, keepalive_s=60),
                timeline=timeline,
            )
        ) as stream,
    ):
        assert await anext(stream) == b": stream open\n\n"
        traffic = asyncio.create_task(business())
        try:
            async with asyncio.timeout(3):
                saw_business = False
                async for frame in stream:
                    saw_business |= b'"agent_updated"' in frame
                    assert b'"heartbeat"' not in frame
                    if b'"head_seq":"6"' in frame:
                        assert saw_business and sends >= 10
                        break
        finally:
            traffic.cancel()
            with suppress(asyncio.CancelledError):
                await traffic


@pytest.mark.parametrize("queued", [False, True])
async def test_revoked_access_discards_a_head_in_flight_or_queued(
    event_bus: EventBus,
    queued: bool,
) -> None:
    started = asyncio.Event()
    finish = asyncio.Event()
    allowed = True

    async def read(ids: list[int]) -> dict[int, int]:
        started.set()
        await finish.wait()
        return dict.fromkeys(ids, 1)

    async def authorize() -> bool:
        return allowed

    reader = HeadReader(read, timeout=2)
    timeline = TimelineFeed(
        {7},
        reader,
        interval=60,
        monotonic=asyncio.get_running_loop().time,
        authorize=authorize,
    )
    async with (
        reader.running(),
        aclosing(
            merged_event_stream(
                event_bus,
                cast(Request, FakeRequest()),
                channels=("all",),
                agent_filter={7},
                throttle_rate=60,
                pending_limit=16,
                cadence=SseCadence(),
                timeline=timeline,
            )
        ) as stream,
        asyncio.timeout(3),
    ):
        assert await anext(stream) == b": stream open\n\n"
        await started.wait()
        if queued:
            finish.set()
            while timeline.frames.empty():
                await asyncio.sleep(0)
        allowed = False
        finish.set()
        assert await anext(stream, None) is None


async def _stream_session(
    request: Request,
    agent: int,
) -> None:
    async def route(request: Request) -> StreamingResponse:
        return await get_merged_stream(request, agents=str(agent), channels="all", timeline="2")

    response = await cluster_auth_middleware(request, route)
    assert isinstance(response, StreamingResponse)
    state = cast(AuthAppState, request.app.state)
    body = cast("AsyncGenerator[bytes, None]", response.body_iterator)
    async with aclosing(body) as stream, asyncio.timeout(5):
        assert await anext(stream) == b": stream open\n\n"
        assert b'"head_seq":"1"' in await anext(stream)
        assert await asyncio.to_thread(
            SessionStore(state.db_pool).revoke, request.cookies[cookie_name()]
        )
        payload = TimelineDraft(
            agent_id=agent,
            epoch=0,
            context_id=str(uuid4()),
            turn_id=str(uuid4()),
            block_id=None,
            delta_seq="1",
            op="append",
            text="test draft",
            started_at="2026-12-04T05:00:00.000Z",
        )
        _ = await state.bus.publish_best_effort(payload.model_dump_json())
        assert await anext(stream, None) is None


def test_revoked_timeline_session_closes_before_sending_draft(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    from base.db.tests.identity_rows import create_agent

    agent = create_agent(db_conn)
    _ = db_conn.execute(
        "INSERT INTO agents_meta(id,status,machine) VALUES (%s,'idling','timeline-session')",
        (agent,),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) VALUES (%s,0,'meiva','birth')",
        (agent,),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq) VALUES (%s,0,%s,true,1)",
        (agent, uuid4()),
    )
    db_conn.commit()
    seed_login_password(unit_home)
    with anonymous_gateway_client() as client:
        login = client.post("/api/auth/login", json={"password": LOGIN_PASSWORD})
        assert login.status_code == 200
        token = login.cookies[cookie_name()]

        async def receive() -> Message:
            await asyncio.Future[None]()
            raise AssertionError("The test never disconnects the client")

        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/stream",
                "query_string": b"",
                "app": client.app,
                "headers": [(b"cookie", f"{cookie_name()}={token}".encode())],
            },
            receive=receive,
        )
        portal = getattr(client, "portal", None)
        assert isinstance(portal, BlockingPortal)
        portal.call(_stream_session, request, agent)


def _seed_visible_agent(
    db_conn: psycopg.Connection,
    *,
    display_to_user: bool,
    last_active_at: datetime | None = None,
    v2_last_seq: int | None = None,
    eval_isolation: bool = False,
) -> int:
    agent_id = create_agent(db_conn)
    overlay = json.dumps({"eval_isolation": True}) if eval_isolation else None
    ts = last_active_at or datetime.now(UTC)
    _ = db_conn.execute(
        "INSERT INTO agents_meta(id, status, machine, display_to_user, last_active_at, config_overlay) "
        "VALUES (%s, 'idling', 'visible-stream-test', %s, %s, %s::jsonb)",
        (agent_id, display_to_user, ts, overlay),
    )
    if v2_last_seq is not None:
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id, seq, harness, switched_by) "
            "VALUES (%s, 0, 'meiva', 'birth')",
            (agent_id,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id, epoch, context_id, active, last_seq) "
            "VALUES (%s, 0, %s, true, %s)",
            (agent_id, uuid4(), v2_last_seq),
        )
    db_conn.commit()
    return agent_id


def _chat_json(agent_id: int, content: str) -> str:
    return ChatDelta(agent_id=agent_id, item_id="1.0", content=content).model_dump_json()


def _draft_json(agent_id: int, text: str) -> str:
    return TimelineDraft(
        agent_id=agent_id,
        epoch=0,
        context_id=str(uuid4()),
        turn_id=str(uuid4()),
        block_id=None,
        delta_seq="1",
        op="append",
        text=text,
        started_at="2026-12-04T05:00:00.000Z",
    ).model_dump_json()


def _events_on(frames: list[dict[str, Any]], channel: str) -> list[dict[str, Any]]:
    return [
        ev
        for frame in frames
        if frame.get("ch") == channel
        for ev in cast(list[dict[str, Any]], frame.get("events", []))
        if ev.get("role") != "heartbeat"
    ]


def _head_map(frames: list[dict[str, Any]]) -> dict[int, str]:
    return {
        int(ev["agent_id"]): str(ev["head_seq"])
        for ev in _events_on(frames, "all")
        if ev.get("role") == "timeline_head"
    }


def _has_content(frames: list[dict[str, Any]], content: str) -> bool:
    return any(ev.get("content") == content for ev in _events_on(frames, "all"))


async def _collect_until(
    stream: AsyncGenerator[bytes, None],
    predicate: Callable[[list[dict[str, Any]]], bool],
    *,
    timeout: float = 5.0,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    async with asyncio.timeout(timeout):
        async for raw in stream:
            if not raw.startswith(b"data: "):
                continue
            parsed = json.loads(raw[len(b"data: ") :].decode().strip())
            assert isinstance(parsed, dict)
            collected.append(cast(dict[str, Any], parsed))
            if predicate(collected):
                return collected
    raise AssertionError(f"stream ended before predicate matched; saw {collected}")


def _run_visible_stream(
    unit_home: Path,
    scenario: Callable[[AuthAppState, Request, AsyncGenerator[bytes, None]], Awaitable[None]],
    *,
    config: GatewayConfig | None = None,
    agents: str | None = None,
    channels: str | None = "all",
    timeline: Literal["2"] | None = "2",
) -> None:
    seed_login_password(unit_home)
    with anonymous_gateway_client(config=config) as client:
        token = client.post("/api/auth/login", json={"password": LOGIN_PASSWORD}).cookies[
            cookie_name()
        ]

        async def receive() -> Message:
            await asyncio.Future[None]()
            raise AssertionError("test never disconnects client")

        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/stream",
                "query_string": b"",
                "app": client.app,
                "headers": [(b"cookie", f"{cookie_name()}={token}".encode())],
            },
            receive=receive,
        )

        async def runner() -> None:
            async def route(req: Request) -> StreamingResponse:
                return await get_merged_stream(
                    req, agents=agents, channels=channels, timeline=timeline, visible=True
                )

            response = await cluster_auth_middleware(request, route)
            assert isinstance(response, StreamingResponse)
            state = cast(AuthAppState, request.app.state)
            body = cast("AsyncGenerator[bytes, None]", response.body_iterator)
            async with aclosing(body) as stream:
                assert await anext(stream) == b": stream open\n\n"
                await scenario(state, request, stream)

        portal = getattr(client, "portal", None)
        assert isinstance(portal, BlockingPortal)
        portal.call(runner)


def test_visible_stream_pushes_only_visible_agents_and_initial_heads(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    vis_a = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=11)
    vis_b = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=22)
    hidden = _seed_visible_agent(db_conn, display_to_user=False, v2_last_seq=33)

    async def scenario(
        state: AuthAppState, _req: Request, stream: AsyncGenerator[bytes, None]
    ) -> None:
        head_frames = await _collect_until(
            stream, lambda fs: _head_map(fs).keys() >= {vis_a, vis_b}
        )
        assert _head_map(head_frames) == {vis_a: "11", vis_b: "22"}
        _ = await state.bus.publish_best_effort(_chat_json(hidden, "secret-chat"))
        _ = await state.bus.publish_best_effort(_draft_json(hidden, "secret-draft"))
        _ = await state.bus.publish_best_effort(_draft_json(vis_a, "visible-draft"))
        _ = await state.bus.publish_best_effort(_chat_json(vis_b, "visible-chat"))
        live = _events_on(
            await _collect_until(stream, lambda fs: _has_content(fs, "visible-chat")), "all"
        )
        assert not any(ev.get("agent_id") == hidden for ev in live)
        assert any(
            ev.get("agent_id") == vis_a and ev.get("role") == "timeline_draft" for ev in live
        )

    _run_visible_stream(unit_home, scenario)


def test_visible_stream_combines_visible_set_with_pinned_hidden_agent(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    vis = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=5)
    pinned = _seed_visible_agent(db_conn, display_to_user=False, v2_last_seq=9)
    other_hidden = _seed_visible_agent(db_conn, display_to_user=False, v2_last_seq=13)

    async def scenario(
        state: AuthAppState, _req: Request, stream: AsyncGenerator[bytes, None]
    ) -> None:
        heads = await _collect_until(stream, lambda fs: _head_map(fs).keys() >= {vis, pinned})
        assert _head_map(heads) == {vis: "5", pinned: "9"}
        _ = await state.bus.publish_best_effort(_chat_json(other_hidden, "drop-me"))
        _ = await state.bus.publish_best_effort(_draft_json(pinned, "pinned-draft"))
        _ = await state.bus.publish_best_effort(_chat_json(pinned, "pinned-chat"))
        _ = await state.bus.publish_best_effort(_chat_json(vis, "vis-sentinel"))
        events = _events_on(
            await _collect_until(stream, lambda fs: _has_content(fs, "vis-sentinel")), "all"
        )
        assert not any(ev.get("agent_id") == other_hidden for ev in events)
        assert any(
            ev.get("agent_id") == pinned and ev.get("role") == "timeline_draft" for ev in events
        )
        assert any(
            ev.get("agent_id") == pinned and ev.get("content") == "pinned-chat" for ev in events
        )

    _run_visible_stream(unit_home, scenario, agents=str(pinned))


def test_visible_stream_dynamic_unhide_delivers_head_and_events_without_reconnect(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    initial_vis = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=1)
    hidden = _seed_visible_agent(db_conn, display_to_user=False, v2_last_seq=44)
    base_cfg = gateway_test_config()
    cfg = replace(base_cfg, sse=replace(base_cfg.sse, timeline_head_interval_seconds=60.0))

    async def scenario(
        state: AuthAppState, _req: Request, stream: AsyncGenerator[bytes, None]
    ) -> None:
        init = await _collect_until(stream, lambda fs: initial_vis in _head_map(fs))
        assert hidden not in _head_map(init)
        with state.db_pool.connection() as conn:
            _ = conn.execute(
                "UPDATE agents_meta SET display_to_user = TRUE WHERE id = %s", (hidden,)
            )
            conn.commit()
        _ = await state.bus.publish_best_effort(AgentUpdated(agent_id=hidden).model_dump_json())
        _ = await _collect_until(stream, lambda fs: _head_map(fs).get(hidden) == "44")
        _ = await state.bus.publish_best_effort(_draft_json(hidden, "unhidden-draft"))
        _ = await state.bus.publish_best_effort(_chat_json(hidden, "unhidden-chat"))
        live = _events_on(
            await _collect_until(stream, lambda fs: _has_content(fs, "unhidden-chat")), "all"
        )
        assert any(
            ev.get("agent_id") == hidden and ev.get("role") == "timeline_draft" for ev in live
        )

    _run_visible_stream(unit_home, scenario, config=cfg)


def test_visible_stream_dynamic_spawn_delivers_head_and_events_without_reconnect(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    initial_vis = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=1)
    base_cfg = gateway_test_config()
    cfg = replace(base_cfg, sse=replace(base_cfg.sse, timeline_head_interval_seconds=60.0))

    async def scenario(
        state: AuthAppState, _req: Request, stream: AsyncGenerator[bytes, None]
    ) -> None:
        _ = await _collect_until(stream, lambda fs: initial_vis in _head_map(fs))
        with state.db_pool.connection() as conn:
            spawned = _seed_visible_agent(conn, display_to_user=True, v2_last_seq=77)
        _ = await state.bus.publish_best_effort(AgentSpawned(agent_id=spawned).model_dump_json())
        _ = await _collect_until(stream, lambda fs: _head_map(fs).get(spawned) == "77")
        _ = await state.bus.publish_best_effort(_chat_json(spawned, "spawned-chat"))
        _ = await _collect_until(stream, lambda fs: _has_content(fs, "spawned-chat"))

    _run_visible_stream(unit_home, scenario, config=cfg)


def test_visible_stream_dynamic_hide_stops_detail_and_drafts_unless_pinned(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    stay_vis = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=1)
    to_hide = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=2)
    pinned = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=3)

    async def scenario(
        state: AuthAppState, _req: Request, stream: AsyncGenerator[bytes, None]
    ) -> None:
        _ = await _collect_until(
            stream, lambda fs: _head_map(fs).keys() >= {stay_vis, to_hide, pinned}
        )
        with state.db_pool.connection() as conn:
            _ = conn.execute(
                "UPDATE agents_meta SET display_to_user = FALSE WHERE id = ANY(%s)",
                ([to_hide, pinned],),
            )
            conn.commit()
        for aid in (to_hide, pinned):
            _ = await state.bus.publish_best_effort(AgentUpdated(agent_id=aid).model_dump_json())
        _ = await state.bus.publish_best_effort(_chat_json(to_hide, "hidden-chat-drop"))
        _ = await state.bus.publish_best_effort(_draft_json(to_hide, "hidden-draft-drop"))
        _ = await state.bus.publish_best_effort(_chat_json(pinned, "pinned-still-flows"))
        _ = await state.bus.publish_best_effort(_draft_json(pinned, "pinned-draft-still-flows"))
        _ = await state.bus.publish_best_effort(_chat_json(stay_vis, "done-sentinel"))
        after = await _collect_until(stream, lambda fs: _has_content(fs, "done-sentinel"))
        all_events = _events_on(after, "all")
        global_events = _events_on(after, "global")
        assert not any(ev.get("agent_id") == to_hide for ev in all_events)
        assert any(
            ev.get("agent_id") == pinned and ev.get("content") == "pinned-still-flows"
            for ev in all_events
        )
        assert any(
            ev.get("agent_id") == pinned and ev.get("role") == "timeline_draft" for ev in all_events
        )
        assert any(
            ev.get("agent_id") == to_hide and ev.get("role") == "agent_updated"
            for ev in global_events
        )

    _run_visible_stream(unit_home, scenario, agents=str(pinned), channels="global,all")


def test_visible_stream_truncates_deterministically_by_last_active_at_desc(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    now = datetime.now(UTC)
    oldest = _seed_visible_agent(
        db_conn, display_to_user=True, last_active_at=now - timedelta(hours=3), v2_last_seq=1
    )
    tie_ts = now - timedelta(hours=1)
    tie_older_id = _seed_visible_agent(
        db_conn, display_to_user=True, last_active_at=tie_ts, v2_last_seq=2
    )
    tie_newer_id = _seed_visible_agent(
        db_conn, display_to_user=True, last_active_at=tie_ts, v2_last_seq=3
    )
    newest = _seed_visible_agent(db_conn, display_to_user=True, last_active_at=now, v2_last_seq=4)
    assert tie_newer_id > tie_older_id

    base_cfg = gateway_test_config()
    cfg = replace(
        base_cfg,
        sse=replace(
            base_cfg.sse, max_visible_agents_per_stream=2, timeline_head_interval_seconds=60.0
        ),
    )

    async def scenario(
        state: AuthAppState, _req: Request, stream: AsyncGenerator[bytes, None]
    ) -> None:
        init = await _collect_until(
            stream, lambda fs: _head_map(fs).keys() >= {newest, tie_newer_id}
        )
        assert set(_head_map(init)) == {newest, tie_newer_id}
        with state.db_pool.connection() as conn:
            _ = conn.execute(
                "UPDATE agents_meta SET last_active_at = %s WHERE id = %s",
                (now + timedelta(minutes=5), oldest),
            )
            conn.commit()
        _ = await state.bus.publish_best_effort(AgentUpdated(agent_id=oldest).model_dump_json())
        _ = await _collect_until(stream, lambda fs: oldest in _head_map(fs))
        _ = await state.bus.publish_best_effort(_chat_json(tie_newer_id, "evicted"))
        _ = await state.bus.publish_best_effort(_chat_json(oldest, "promoted"))
        after = _events_on(
            await _collect_until(stream, lambda fs: _has_content(fs, "promoted")), "all"
        )
        assert not any(ev.get("agent_id") == tie_newer_id for ev in after)

    _run_visible_stream(unit_home, scenario, config=cfg)


def test_visible_stream_enforces_eval_isolation_and_session_revocation(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    isolated_caller = _seed_visible_agent(db_conn, display_to_user=False, eval_isolation=True)
    visible_agent = _seed_visible_agent(db_conn, display_to_user=True, v2_last_seq=1)

    with gateway_test_client(raise_server_exceptions=False) as client:
        for query in (
            f"channels=all&visible=true&caller=agent:{isolated_caller}",
            f"channels=all&visible=true&timeline=2&caller=agent:{isolated_caller}",
        ):
            response = client.get(f"/api/stream?{query}")
            assert response.status_code == 403
            assert "eval-isolated" in response.text

    async def revoke_scenario(
        state: AuthAppState, req: Request, stream: AsyncGenerator[bytes, None]
    ) -> None:
        assert await asyncio.to_thread(
            SessionStore(state.db_pool).revoke, req.cookies[cookie_name()]
        )
        _ = await state.bus.publish_best_effort(
            _chat_json(visible_agent, "must-not-leak-after-revoke")
        )
        async with asyncio.timeout(5):
            assert await anext(stream, None) is None

    _run_visible_stream(unit_home, revoke_scenario, timeline=None)


@pytest.mark.parametrize(
    ("query", "detail"),
    [
        ("channels=global&visible=true", "Visible agent streaming requires the all channel"),
        (
            f"channels=all&visible=true&agents={','.join(str(i) for i in range(1, MAX_AGENTS_PER_STREAM + 2))}",
            f"at most {MAX_AGENTS_PER_STREAM}",
        ),
        ("channels=all&visible=true&agents=-1", "valid agent ids"),
        (
            "channels=all&timeline=2",
            "Timeline streaming requires a bounded agents filter and the all channel",
        ),
    ],
)
def test_visible_stream_rejects_invalid_queries(query: str, detail: str) -> None:
    with gateway_test_client(raise_server_exceptions=False) as client:
        response = client.get(f"/api/stream?{query}")
    assert response.status_code == 422
    assert detail in response.text
