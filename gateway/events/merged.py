# meiva:note
# One SSE connection carries the Web UI's event projections as two named
# channels, so a browser holds one socket instead of one per projection. Every
# channel owns its bounded queue and its own error frame; a shed payload is
# counted for the client and for the ops series, never silently dropped.
# meiva:link gateway/events/docs/sse/sse.md
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass
from functools import partial
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from redis.asyncio.client import PubSub

from base import telemetry
from base.api_contracts.runtime_event import MAX_SEQ
from base.events.live.bus import EventBus
from base.events.live.projection import (
    EVENT_ADAPTER,
    GLOBAL_ROLES,
    AgentSpawned,
    AgentUpdated,
    Event,
    TimelineDraft,
    TimelineHead,
)
from base.events.live.redis_client import AuthRetryAsyncRedis, retry_auth_failures_async
from base.events.live.redis_resilience import AuthRetry
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.events.sse import (
    REDIS_ACL_ERRORS,
    REDIS_IO_ERRORS,
    close_pubsub,
    get_pubsub_message,
)
from gateway.events.sse_frames import SseCadence, parse_agent_ids, sse_frame, warm_frame
from gateway.events.timeline_heads import MAX_AGENTS_PER_STREAM, TimelineFeed, TimelineHeadsAppState
from gateway.events.visible_agents import (
    VISIBLE_READ_ERRORS,
    VisibleAgentFilter,
    load_visible_agents_async,
    read_agent_visible_async,
)
from gateway.http.auth.cluster_middleware import stream_credential_valid
from gateway.http.config import gateway_config, gateway_state, state_as
from gateway.http.middleware import runtime_metrics, stopping

router = APIRouter()
_log = logging.getLogger(__name__)

Channel = Literal["global", "all"]
CHANNELS: tuple[Channel, ...] = ("global", "all")

_EVENTS_SOURCE_OWNER: Channel = "all"

_DROP_REPORT_INTERVAL_S = 10.0


def parse_channels(raw: str | None) -> tuple[Channel, ...]:
    if raw is None:
        return CHANNELS
    requested: list[Channel] = []
    for token in raw.split(","):
        name = token.strip()
        if not name:
            continue
        if name not in CHANNELS:
            raise HTTPException(
                status_code=422,
                detail=f"channels must be a comma-separated subset of {list(CHANNELS)}",
            )
        if name not in requested:
            requested.append(name)
    if not requested:
        raise HTTPException(status_code=422, detail="channels must name at least one channel")
    return tuple(requested)


def parse_agents(raw: str | None) -> set[int] | None:
    try:
        return parse_agent_ids(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="agents must be comma-separated integers"
        ) from exc


def merged_frame(channel: Channel, events: Sequence[str], dropped: int = 0) -> bytes:
    body = f'{{"ch":"{channel}","events":[' + ",".join(events) + "]}"
    if dropped:
        body = body[:-1] + f',"dropped":{dropped}}}'
    return sse_frame(body)


def channel_error_frame(channel: Channel, message: str) -> bytes:
    return sse_frame(json.dumps({"ch": channel, "error": message}))


# meiva:note
# One channel's pending payloads between two flushes, capped. A full queue sheds
# its OLDEST payload (the agent-side publisher's own policy) so the newest state
# survives, and counts every shed or unusable payload for the frame and for the
# `sse_drop` report.
# meiva:link gateway/events/docs/sse/sse.md
class ChannelQueue:
    def __init__(self, channel: Channel, limit: int) -> None:
        self.channel = channel
        self.limit = limit
        self.pending: list[str] = []
        self.dropped = 0
        self.shed = 0
        self.unreported = 0
        self.reported_at = -math.inf

    def add(self, payload: str) -> None:
        if len(self.pending) >= self.limit:
            del self.pending[0]
            self._note_drop()
        self.pending.append(payload)

    def add_unparseable(self) -> None:
        self._note_drop()

    def _note_drop(self) -> None:
        self.dropped += 1
        self.shed += 1
        self.unreported += 1

    def take(self) -> tuple[list[str], int]:
        events, self.pending = self.pending, []
        shed, self.shed = self.shed, 0
        return events, shed

    def report_due(self, now: float) -> int:
        if not self.unreported or now - self.reported_at < _DROP_REPORT_INTERVAL_S:
            return 0
        return self._take_unreported(now)

    def report_remaining(self, now: float) -> int:
        return self._take_unreported(now)

    def _take_unreported(self, now: float) -> int:
        self.reported_at = now
        n = self.unreported
        self.unreported = 0
        return n


PubsubPair = tuple[PubSub, AuthRetryAsyncRedis]


def _report_drops(queue: ChannelQueue, n: int) -> None:
    if not n:
        return
    _log.warning(
        "sse merged channel shed payloads: channel=%s reported=%d total=%d limit=%d",
        queue.channel,
        n,
        queue.dropped,
        queue.limit,
    )
    try:
        telemetry.emit("telemetry", "sse_drop", attributes={"kind": "queue_full", "n": n})
    except RuntimeError:
        _log.warning("sse merged drop report failed: channel=%s n=%d", queue.channel, n)


# meiva:note
# The error frame text every channel served by a failed source carries.
def subscribe_errors(served: Sequence[Channel], exc: BaseException) -> dict[Channel, str]:
    message = f"event stream interrupted: {type(exc).__name__}"
    return dict.fromkeys(served, message)


# meiva:note
# Open an async Redis pubsub client pair for the merged SSE stream.
# meiva:link gateway/events/docs/sse/sse.md
def open_pubsub(bus: EventBus) -> PubsubPair:
    client = bus.open_async_redis()
    pubsub = client.pubsub()  # pyright: ignore[reportUnknownMemberType]
    return pubsub, client


def _deliver_event(
    event: Event,
    payload: str,
    queues: dict[Channel, ChannelQueue],
    timeline: TimelineFeed | None,
    *,
    allow_all: bool,
    allow_global: bool,
) -> None:
    if isinstance(event, TimelineHead):
        if allow_all and timeline is not None:
            timeline.hint(event)
        return
    if isinstance(event, TimelineDraft):
        if allow_all and timeline is not None and timeline.allows_draft(event):
            queues["all"].add(payload)
        return
    if allow_all and "all" in queues:
        queues["all"].add(payload)
    if allow_global and "global" in queues and event.role in GLOBAL_ROLES:
        queues["global"].add(payload)


async def _route(
    payload: str,
    queues: dict[Channel, ChannelQueue],
    agent_filter: set[int] | None,
    visible_filter: VisibleAgentFilter | None,
    timeline: TimelineFeed | None,
) -> None:
    try:
        event = EVENT_ADAPTER.validate_json(payload)
    except ValidationError:
        queues[_EVENTS_SOURCE_OWNER].add_unparseable()
        return
    if visible_filter is not None:
        if (
            isinstance(event, (AgentSpawned, AgentUpdated))
            and await visible_filter.on_lifecycle_event(event)
            and timeline is not None
        ):
            timeline.set_agents(visible_filter.watched)
        _deliver_event(
            event,
            payload,
            queues,
            timeline,
            allow_all=visible_filter.allows(event.agent_id),
            allow_global=True,
        )
        return
    allowed = agent_filter is None or event.agent_id == 0 or event.agent_id in agent_filter
    _deliver_event(
        event,
        payload,
        queues,
        timeline,
        allow_all=allowed,
        allow_global=allowed,
    )


async def _drain(
    pubsub: PubSub,
    request: Request,
    flush_interval: float,
    queues: dict[Channel, ChannelQueue],
    agent_filter: set[int] | None,
    visible_filter: VisibleAgentFilter | None,
    auth_retry: AuthRetry,
    timeline: TimelineFeed | None,
) -> bool:
    if stopping.is_stopping() or await request.is_disconnected():
        return True
    deadline = time.monotonic() + flush_interval
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        poll = min(remaining, 0.1)
        msg = await retry_auth_failures_async(
            lambda poll=poll: get_pubsub_message(pubsub, poll), auth_retry=auth_retry
        )
        if msg is None:
            break
        payload = msg["data"]
        if not isinstance(payload, str):
            continue
        await _route(payload, queues, agent_filter, visible_filter, timeline)
    return False


async def _drain_result(reading: Coroutine[object, object, bool]) -> bool | Exception:
    try:
        return await reading
    except REDIS_IO_ERRORS + REDIS_ACL_ERRORS as exc:
        return exc


async def _drain_frames(
    reading: Coroutine[object, object, bool], timeline: TimelineFeed | None
) -> AsyncGenerator[bytes | bool | Exception, None]:
    if timeline is None:
        yield await _drain_result(reading)
        return
    async with asyncio.TaskGroup() as group:
        drain = group.create_task(_drain_result(reading))
        try:
            while not drain.done() or not timeline.frames.empty():
                heads = group.create_task(timeline.frames.get())
                await asyncio.wait((drain, heads), return_when=asyncio.FIRST_COMPLETED)
                if heads.done():
                    yield merged_frame("all", [event.model_dump_json() for event in heads.result()])
                else:
                    heads.cancel()
            yield drain.result()
        except GeneratorExit:
            return
        finally:
            drain.cancel()


# meiva:note
# The Redis channels a stream subscribes to, each with the merged channels it serves.
def plan_sources(bus_channel: str, channels: Sequence[Channel]) -> list[tuple[str, list[Channel]]]:
    return [(bus_channel, list(channels))]


async def attach_sources(
    bus: EventBus, pubsub: PubSub, channels: Sequence[Channel]
) -> tuple[list[tuple[str, list[Channel]]], dict[Channel, str]]:
    sources = plan_sources(bus.channel, channels)
    errors: dict[Channel, str] = {}
    for source, served in sources:
        try:
            await retry_auth_failures_async(
                lambda source=source: pubsub.subscribe(source), auth_retry=bus.auth_retry
            )
        except REDIS_IO_ERRORS + REDIS_ACL_ERRORS as exc:
            _log.warning("sse merged subscribe failed: source=%s %r", source, exc)
            errors.update(subscribe_errors(served, exc))
    return sources, errors


# meiva:note
# The frames one flush sends, the events they carry, and the drops now due for a report.
def flush_frames(
    queues: dict[Channel, ChannelQueue], now: float
) -> tuple[list[bytes], int, list[tuple[ChannelQueue, int]]]:
    frames: list[bytes] = []
    events_sent = 0
    due: list[tuple[ChannelQueue, int]] = []
    for channel, queue in queues.items():
        events, dropped = queue.take()
        if events:
            frames.append(merged_frame(channel, events, dropped))
            events_sent += len(events)
        due.append((queue, queue.report_due(now)))
    return frames, events_sent, due


# meiva:note
# Flushes every merged channel once per throttle window, so streaming deltas keep
# the batch endpoint's cadence. Lifetime defenses mirror `event_stream`:
# subscription failure is a frame, not a crash; the yields sit inside the try so a
# client abort still closes the pubsub socket; `stopping` ends a gateway handover.
# meiva:link gateway/events/docs/sse/sse.md
async def _finish(
    pubsub: PubSub,
    client: AuthRetryAsyncRedis,
    sources: Sequence[tuple[str, list[Channel]]],
    queues: dict[Channel, ChannelQueue],
    opened: float,
    data_frames: int,
    total_events: int,
) -> None:
    for queue in queues.values():
        _report_drops(queue, queue.report_remaining(time.monotonic()))
    _log.info(
        "sse merged detach: duration=%.1fs data_frames=%d total_events=%d dropped=%s",
        time.monotonic() - opened,
        data_frames,
        total_events,
        {channel: queue.dropped for channel, queue in queues.items()},
    )
    await close_pubsub(pubsub, client, [source for source, _ in sources])


async def merged_event_stream(
    bus: EventBus,
    request: Request,
    *,
    channels: Sequence[Channel],
    agent_filter: set[int] | None,
    throttle_rate: float,
    pending_limit: int,
    cadence: SseCadence,
    timeline: TimelineFeed | None = None,
    visible_filter: VisibleAgentFilter | None = None,
    authorize: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncGenerator[bytes, None]:
    pubsub, client = open_pubsub(bus)
    queues: dict[Channel, ChannelQueue] = {
        channel: ChannelQueue(channel, pending_limit) for channel in channels
    }
    opened = time.monotonic()
    flush_interval = 1.0 / throttle_rate
    _log.info(
        "sse merged attach: channels=%s throttle_rate=%.1f/s pending_limit=%d visible=%s",
        list(channels),
        throttle_rate,
        pending_limit,
        visible_filter is not None,
    )
    async with (
        AsyncExitStack() as resources,
        aclosing(
            _merged_frames(
                bus,
                request,
                channels,
                agent_filter,
                visible_filter,
                cadence,
                timeline,
                pubsub,
                client,
                queues,
                opened,
                flush_interval,
                resources,
            )
        ) as frames,
    ):
        try:
            async for frame in frames:
                if timeline is not None:
                    if not await timeline.refresh_access():
                        return
                elif authorize is not None and not await authorize():
                    return
                yield frame
        except GeneratorExit:
            return


def _disconnect_frames(
    queues: dict[Channel, ChannelQueue], *, result: bool | Exception
) -> list[bytes]:
    if isinstance(result, Exception):
        _log.warning("sse merged pubsub read failed: %r", result)
        return [
            channel_error_frame(channel, f"event stream interrupted: {type(result).__name__}")
            for channel in queues
        ]
    return []


@dataclass
class _StreamCounts:
    frames: int = 0
    events: int = 0


async def _merged_frames(
    bus: EventBus,
    request: Request,
    channels: Sequence[Channel],
    agent_filter: set[int] | None,
    visible_filter: VisibleAgentFilter | None,
    cadence: SseCadence,
    timeline: TimelineFeed | None,
    pubsub: PubSub,
    client: AuthRetryAsyncRedis,
    queues: dict[Channel, ChannelQueue],
    opened: float,
    flush_interval: float,
    resources: AsyncExitStack,
) -> AsyncGenerator[bytes, None]:
    counts = _StreamCounts()
    metrics_opened = False
    try:
        _, errors = await attach_sources(bus, pubsub, channels)
        for channel, message in errors.items():
            yield channel_error_frame(channel, message)
        if len(errors) == len(channels):
            return
        if visible_filter is not None:
            try:
                watched = await visible_filter.initialize()
            except VISIBLE_READ_ERRORS as exc:
                _log.warning("sse merged visible agents init failed: %r", exc)
                for channel in queues:
                    yield channel_error_frame(
                        channel, f"event stream interrupted: {type(exc).__name__}"
                    )
                return
            if timeline is not None:
                timeline.set_agents(watched)
        runtime_metrics.sse_opened("merged")
        metrics_opened = True

        if timeline is not None:
            await resources.enter_async_context(timeline.running())
        yield b": stream open\n\n"

        async with aclosing(
            _stream_frames(
                bus,
                request,
                pubsub,
                agent_filter,
                visible_filter,
                cadence,
                timeline,
                queues,
                flush_interval,
                counts,
            )
        ) as frames:
            async for frame in frames:
                yield frame
    finally:
        if metrics_opened:
            runtime_metrics.sse_closed("merged")
        await _finish(
            pubsub,
            client,
            plan_sources(bus.channel, channels),
            queues,
            opened,
            counts.frames,
            counts.events,
        )


async def _stream_frames(
    bus: EventBus,
    request: Request,
    pubsub: PubSub,
    agent_filter: set[int] | None,
    visible_filter: VisibleAgentFilter | None,
    cadence: SseCadence,
    timeline: TimelineFeed | None,
    queues: dict[Channel, ChannelQueue],
    flush_interval: float,
    counts: _StreamCounts,
) -> AsyncGenerator[bytes, None]:
    last_data_frame = last_comment = time.monotonic()
    while timeline is None or not timeline.closed:
        reading = _drain(
            pubsub,
            request,
            flush_interval,
            queues,
            agent_filter,
            visible_filter,
            bus.auth_retry,
            timeline,
        )
        async with aclosing(_drain_frames(reading, timeline)) as drained:
            async for result in drained:
                if isinstance(result, bytes):
                    yield result
                    continue
                if result is not False:
                    pending = _disconnect_frames(queues, result=result)
                    break
            else:
                pending = None
        if pending is not None:
            for frame in pending:
                yield frame
            return

        now = time.monotonic()
        frames, events_sent, due = flush_frames(queues, now)
        for queue, count in due:
            _report_drops(queue, count)
        if frames:
            counts.frames += len(frames)
            counts.events += events_sent
            last_data_frame = last_comment = now
            for frame in frames:
                yield frame
        else:
            frame, last_comment, last_data_frame = warm_frame(
                now, last_comment, last_data_frame, cadence
            )
            if frame is not None:
                yield frame


async def _timeline_access(request: Request) -> bool:
    if "caller" in request.query_params:
        try:
            await asyncio.to_thread(deny_isolated_result_read, request)
        except HTTPException:
            return False
    return await stream_credential_valid(request)


def _validate_explicit_agents(selected_agents: set[int]) -> bool:
    return len(selected_agents) <= MAX_AGENTS_PER_STREAM and all(
        0 <= agent <= MAX_SEQ for agent in selected_agents
    )


def _validate_stream_query(
    selected_channels: Sequence[Channel],
    selected_agents: set[int] | None,
    *,
    timeline: Literal["2"] | None,
    visible: bool,
) -> None:
    if visible:
        if "all" not in selected_channels:
            raise HTTPException(422, "Visible agent streaming requires the all channel")
        if selected_agents is not None and not _validate_explicit_agents(selected_agents):
            raise HTTPException(
                422,
                f"agents must contain at most {MAX_AGENTS_PER_STREAM} valid agent ids",
            )
    if timeline is not None and (
        "all" not in selected_channels
        or (not visible and selected_agents is None)
        or (selected_agents is not None and not _validate_explicit_agents(selected_agents))
    ):
        raise HTTPException(
            422, "Timeline streaming requires a bounded agents filter and the all channel"
        )


# meiva:note
# `channels` defaults to every channel and refuses an empty or unknown selection;
# `agents` defaults to no filter, and `agents=0` keeps system-level events only.
# `visible=true` dynamically tracks `display_to_user=TRUE` agents on `all` (capped by
# `sse.max_visible_agents_per_stream`) unioned with any optional explicit `agents`.
# Each flush is `data: {"ch": .., "events": [..]}` plus `"dropped"` when that
# channel shed payloads since its previous flush.
# meiva:link gateway/events/docs/sse/sse.md
@router.get("/api/stream")
async def get_merged_stream(
    request: Request,
    agents: str | None = None,
    channels: str | None = None,
    timeline: Literal["2"] | None = None,
    *,
    visible: bool = False,
) -> StreamingResponse:
    sse = gateway_config(request).sse
    selected_channels, selected_agents = parse_channels(channels), parse_agents(agents)
    _validate_stream_query(selected_channels, selected_agents, timeline=timeline, visible=visible)
    authorize: Callable[[], Awaitable[bool]] | None = None
    visible_filter: VisibleAgentFilter | None = None
    feed: TimelineFeed | None = None
    if visible or timeline is not None:
        await asyncio.to_thread(deny_isolated_result_read, request)
        authorize = partial(_timeline_access, request)
    if visible:
        pinned = frozenset((selected_agents or set()) - {0})
        db_pool = gateway_state(request).db_pool
        visible_filter = VisibleAgentFilter(
            pinned=pinned,
            max_visible=sse.max_visible_agents_per_stream,
            load_visible=partial(load_visible_agents_async, db_pool),
            read_visible=partial(read_agent_visible_async, db_pool),
        )
    if timeline is not None:
        watched = (selected_agents or set()) - {0}
        if visible or watched:
            feed = TimelineFeed(
                watched,
                state_as(request, TimelineHeadsAppState).timeline_heads,
                interval=sse.timeline_head_interval_seconds,
                monotonic=gateway_state(request).clock.monotonic,
                authorize=authorize,
            )
    return StreamingResponse(
        merged_event_stream(
            gateway_state(request).bus,
            request,
            channels=selected_channels,
            agent_filter=None if visible else selected_agents,
            throttle_rate=sse.throttle_rate,
            pending_limit=sse.channel_pending_limit,
            cadence=SseCadence(),
            timeline=feed,
            visible_filter=visible_filter,
            authorize=authorize,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
