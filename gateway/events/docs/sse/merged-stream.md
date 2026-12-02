# Merged multi-channel stream (`/api/stream`)

`gateway/events/merged.py` carries several projections over ONE connection, each
frame naming its channel: `data: {"ch": "all", "events": [...], "dropped": 3}`.
It exists because a browser allows six connections per origin and every
single-channel endpoint holds one forever, so a few open tabs starve the
document's own asset requests. `global` and `all` project the events channel; one pubsub
connection is subscribed to it. (A third `alerts` channel carried the gateway's alert rows until
the alert copy was removed; `channels=alerts` is now refused with 422.)

The five single-channel endpoints above are unchanged and remain the contract for
the desktop app, the SDK and every other subscriber. The Web UI reaches the
merged stream only through its own transport switch (`web.sseSingleStream`,
default off).

Merged mode keeps the batch cadence (`gateway.sse_throttle_rate`, one
flush per window), so streaming deltas arrive exactly as fast as on
`/api/system/all`; `global` gains at most one flush interval. Pass
`visible=true` (with the `all` channel, optionally combined with
`agents=<extra_ids>` and `timeline=2`) to multiplex every `display_to_user=TRUE`
agent over one connection with dynamic add/remove on `AgentSpawned` /
`AgentUpdated` and zero SSE reconnects; see [SSE (Server-Sent Events)](sse.md#dynamic-visible-agent-multiplexing-visibletrue).

Isolation, because the connection is now shared by every projection:

- **Per-channel error frames.** A source that refuses its subscription reports
  `{"ch":..,"error":..}` for the channels it serves and the stream keeps
  running for the rest. A read failure on the shared pubsub connection is not a
  per-channel condition: it reports one error frame per channel and ends the
  stream, which is what the single-channel endpoints always did (the browser
  reconnects).
- **Per-channel bounded queues.** Each channel owns its own pending list
  (`gateway.sse_channel_pending_limit`), so a burst on one projection cannot
  starve the other. A full queue sheds its OLDEST payload — the same policy as the
  agent-side `AgentEventPublisher` — keeping the newest state; the turn-end
  snapshot repairs the gap.
- **Drops are counted, never silent.** The flush after a drop carries
  `"dropped": <n>` for that channel, and the count is emitted as the existing
  `sse_drop` telemetry event (`kind=queue_full`, `n`) that the ops panel and the
  `meiva-ops-sse-drop-backlog` alert already read. Reports are aggregated per
  channel (first drop immediately, then at most once per 10 s) so a sustained
  overflow cannot become a write storm.

Parent: [SSE (Server-Sent Events)](sse.md).
