import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from typing import cast
from uuid import uuid4

import psycopg
import pytest
from anyio.from_thread import BlockingPortal
from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.types import Message

from base.events.live.bus import EventBus
from base.events.live.projection import TimelineDraft, TimelineHead
from base.host.net.auth import cookie_name
from gateway.events.merged import get_merged_stream, merged_event_stream
from gateway.events.sse_frames import SseCadence
from gateway.events.timeline_heads import HeadReader, TimelineFeed
from gateway.http.auth.cluster_middleware import cluster_auth_middleware
from gateway.http.auth.router import AuthAppState
from gateway.http.auth.session_store import SessionStore
from gateway.tests.auth.gateway_auth import LOGIN_PASSWORD, seed_login_password
from gateway.tests.auth.gateway_config import anonymous_gateway_client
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
        )
        _ = await state.bus.publish_best_effort(payload.model_dump_json())
        assert await anext(stream, None) is None


def test_revoked_timeline_session_closes_before_sending_draft(
    db_conn: psycopg.Connection,
    unit_home: Path,
) -> None:
    from base.db import create_agent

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
