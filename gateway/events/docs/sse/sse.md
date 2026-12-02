# SSE (Server-Sent Events)

Redis pub/sub → browser EventSource real-time event bridge. The core real-time communication mechanism of the Gateway—every agent output (code_delta, tool result, idle/terminate state change) is broadcast via Redis pub/sub to the `meiva:events` channel, `gateway/events/sse.py` subscribes and forwards to the browser.

## Architecture

```
Agent process ──▶ Redis pub/sub (meiva:events)
                        │
          ┌─────────────┴──────────────┐
          ▼                            ▼
  event_stream (per-event)   throttled_event_stream (batch)
          │                            │
          ▼                            ▼
   Browser EventSource          Browser EventSource
```

## Two Generators

### event_stream (per-event forwarding)
- Each Redis message is immediately forwarded as a frame `data: {event_json}\n\n`, no buffering/batching—the browser receives the same streaming granularity as the terminal UI.
- Parameters: `agent_id` (filter by this when not broadcast), `channel`, `role_filter` (`frozenset[str]`, only forward matching roles), `broadcast` (if True, no agent_id filtering).

### throttled_event_stream (optionally filtered batch throttled)
- With `agent_filter=None`, pushes all events from all agents. With a set, pushes only those agents plus system-level `agent_id=0` events. There is no role filtering; the validated event model supplies `agent_id` in the same drain pass.
- Drain Redis messages into a batch within a flush window, flush at a fixed rate: default `gateway.sse_throttle_rate = 10/sec`.
- Each frame is a JSON array: `data: [{event}, {event}, ...]\n\n`.

## Endpoints (across two routers)

| Endpoint | Generator | Filtering | Defined in |
|---|---|---|---|
| `/api/agents/{id}/events/stream` | event_stream | agent_id | agent_events.py |
| `/api/agents/{id}/system` | event_stream | agent_id + SYSTEM_ROLES | system.py |
| `/api/system` | event_stream(broadcast) | GLOBAL_ROLES | system.py |
| `/api/system/all` | throttled_event_stream | optional comma-separated `?agents=`; `agent_id=0` always passes | system.py |
| `/api/stream` | merged_event_stream | `?channels=` subset + optional `?agents=` + optional `?visible=true` | merged.py |

## Merged multi-channel stream (`/api/stream`)

`gateway/events/merged.py` carries several projections (`global`, `all`) over one connection; its channels, per-channel error frames, bounded queues and drop accounting are in [Merged SSE stream](merged-stream.md).

## Key Features

- **Two wire formats**: `event_stream` each frame is a `events.Event.model_dump_json()`; `throttled_event_stream` each frame is a JSON array of raw payloads.
- **Heartbeat**: every 15 seconds without events, sends `data: {"role":"heartbeat"}` (drives client watchdog); otherwise sends `: hb` comment (keeps TCP/proxy alive but invisible to browser `onmessage`). The decision is the pure `sse_frames.warm_frame(now, last_comment, last_data_frame, cadence)`; the `SseCadence` (heartbeat and keep-alive intervals) is a value the stream takes, so a test runs it with a third of a second instead of fifteen.
- **Subscription failure**: `StreamingResponse` sends HTTP 200 before it iterates either generator. If `pubsub.subscribe()` then fails with a Redis IO or ACL error, the stream sends one `error` data frame and closes; the per-event endpoint sends an object, while the throttled endpoint sends a one-element array.
- **Disconnect detection**: polls `request.is_disconnected()`; the poll window is the `poll_s` argument a handler reads from `gateway.sse_disconnect_poll_seconds` (`MEIVA_SSE_DISCONNECT_POLL_SECONDS`, default 1s).
- **Gateway shutdown**: both generators also poll `gateway.http.middleware.stopping.is_stopping()` each cycle and return cleanly once `gateway.cluster.server.GatewayServer` has marked its shutdown, so an open stream never holds a stop for uvicorn's drain budget; the browser's `EventSource` reconnects to the next gateway.
- **Lifecycle metrics**: successful subscriptions increment the per-mode `meiva_sse_active_connections` gauge and `meiva_sse_opened_total`; generator teardown decrements active depth and increments `meiva_sse_closed_total`. Modes are `filtered`, `throttled` and `merged`; gateway startup publishes zero depth for all three.

## Fault Tolerance

- Redis IO or ACL exceptions during subscription or reading → push an `error` event frame then exit the generator; the frontend can show the failure instead of silently receiving an empty stream.
- In finally, each cleanup step (unsubscribe / pubsub.aclose / client.aclose) is independently suppressed and logged; one failure does not swallow others.

## Pure decisions

- `gateway/events/sse_frames.py` (strict): `SseCadence`, `warm_frame`, `sse_frame`, `sse_batch_frame`, `parse_agent_ids`.
- `gateway/events/events_plan.py` (strict): how a `GET /api/events` request becomes a read (`plan_events`, `next_page_to`): validated filters, the stores, the window, the page and where the next page starts. The routes execute the plan; their statement timeout is `GatewayConfig.events_read_timeout_ms` and the default page is `GatewayConfig.display.events_default_limit`.
- `merged.plan_sources` / `merged.subscribe_errors`: which Redis channel serves which merged channel, and the error text a failed source gives its channels.

Handlers never replace a stream or a reader on `app.state`: a test serves real Redis and real rows, and reaches a Redis failure with an address nothing listens on (`gateway/tests/events/sse_support.py`).

## Entry Points

- `gateway/events/sse.py:event_stream()` — per-event generator
- `gateway/events/sse.py:throttled_event_stream()` — batch throttled generator
- `gateway/events/sse.py:_drain_redis_messages()` — drain batch messages within one flush window
- `gateway/events/merged.py:merged_event_stream()` — merged multi-channel generator
- `gateway/events/merged.py:ChannelQueue` — one channel's bounded pending queue and drop accounting
- `gateway/events/visible_agents.py:VisibleAgentFilter` — server-managed `visible=true` agent filter and dynamic lifecycle reconciler

## Notes

SSE is unidirectional push (server→client). Frontend sends messages to agent via HTTP POST `/api/agents/{id}/messages`, not through SSE.

## Runtime timeline signals

An active V2 reader opens `/api/stream?channels=all&agents=<id>&timeline=2` or
the multiplexed visible-roster form `/api/stream?channels=all&visible=true&timeline=2`
(optionally combined with `&agents=<extra_ids>` to pin hidden agents).
The watched agent set is always bounded and requires the `all` channel.
Unnegotiated streams keep the V1 business envelope. Timeline heads and drafts
are delivered only on the negotiated detail stream.

`timeline_head` wakes an HTTP `after_seq` scan. Redis hints are published
after a source seal commits. A separate monotonic probe reads committed heads
through a dedicated Gateway pool, coalesces overlapping reads, and sends the
latest heads ahead of queued Redis traffic. A failed probe preserves the most
recent head and marks it stale. The HTTP response advances the client's
scan cursor even across invisible rows.

Drafts are short-lived deltas identified by epoch, context, turn, and block.
The reader displays contiguous deltas for its current turn, clears a block
on a skipped delta, and retires confirmed blocks using the HTTP turn fence.
On reconnect the reader clears draft text and restores the fence before
accepting new deltas.

V2 detail streams and `visible=true` streams check `deny_isolated_result_read`
before opening and recheck their original credential (`stream_credential_valid`
plus eval-isolation guard for `caller` queries) before a periodic head probe
and before sending a frame. Browser session validation reads the durable session
row, so a revocation from another gateway also closes the stream and discards
its queued data. The stream never switches credentials after connection.
Reconnects restore the fence and retry the loaded offline ranges with bounded
scans, leaving the live scan cursor in place.

## Dynamic visible-agent multiplexing (`?visible=true`)

`/api/stream` accepts `visible: bool = False` (requiring the `all` channel, and
combinable with optional `agents=<extra_ids>` and/or `timeline=2`):

- **Subscribe-then-snapshot initialization.** After subscribing to Redis
  `meiva:events` (so no concurrent birth/unhide hint can slip past the gap),
  `VisibleAgentFilter.initialize()` loads the current `display_to_user = TRUE`
  ids from `agents_meta` ordered deterministically by `(last_active_at DESC, id DESC)`
  up to `gateway.sse_max_visible_agents_per_stream` (`MEIVA_SSE_MAX_VISIBLE_AGENTS_PER_STREAM`,
  default `MAX_VISIBLE_AGENTS_PER_STREAM = 128`), and unions them with any
  explicitly pinned `agents` ids. When `timeline=2` is active, `TimelineFeed`
  probes all initial watched agents in one coalesced `HeadReader` SQL batch.
- **Zero-reconnect dynamic maintenance.** `AgentSpawned` and `AgentUpdated`
  remain state-free invalidation hints on the wire; when either arrives on the
  shared pubsub stream, `VisibleAgentFilter` checks the agent's committed
  `display_to_user` flag via a primary-key lookup (`WHERE id = %s`):
  - If the agent is now visible and enters `watched`, `TimelineFeed.set_agents`
    wakes immediately (without waiting for the periodic probe interval) to push
    its committed `TimelineHead` (if V2-active), and subsequent detail/draft
    events flow immediately without reconnecting SSE.
  - If the agent becomes hidden and is not in the explicit `agents` pin set, it
    is immediately removed from `watched` and `TimelineFeed` (pruning any queued
    head frame and stopping further detail/draft delivery). When the `global`
    channel is also subscribed on the same stream, `GLOBAL_ROLES` fleet hints
    continue on `global` so the sidebar stays reconciled.
  - When the visible set is at the configured cap, promotions and hides refresh
    the top-N window ordered by `(last_active_at DESC, id DESC)` so membership
    stays bounded and deterministic.
- **Distinct capacity bounds.**
  - `MAX_AGENTS_PER_STREAM = 64` (`gateway/events/timeline_heads.py`) validates
    explicit client-supplied `?agents=` ids (including when combined with
    `visible=true`).
  - `MAX_VISIBLE_AGENTS_PER_STREAM = 128` (`gateway/events/visible_agents.py`,
    configured via `MEIVA_SSE_MAX_VISIBLE_AGENTS_PER_STREAM`, range `1..1024`)
    bounds the server-managed `display_to_user = TRUE` set. Typical visible
    sidebar rosters hold ~30 agents out of ~9k total; 128 gives ~4x headroom
    for active bursts while keeping each `HeadReader` SQL `ANY(%s)` batch well
    below `_MAX_HEAD_BATCH` (256) and bounding per-connection memory and fan-out.
