# Bridge daemon HTTP protocol

The machine's [Bridge](../../external_bridge/README.md) connects outbound to
its Host with the machine's local MCP token. These routes answer the Host's
[own computer only](../../../docs/conventions/data/reachability-and-credentials.md#a-browser-on-this-computer-needs-no-login). `GET /bridge/v1/bindings` lists the
sessions that have claimed an Agent. Every other request names one of them by
`agent_uuid`, `binding_id`, `provider` and `native_session_id`, and the Host
checks that binding under the same commit gate as revocation.

- `POST /bridge/v1/inbox/pull` takes an optional `cursor` (initially 0) and
  `limit` (1 through 100). Follow `next_cursor` while present and restart from
  0 on the next sweep. The Host offers pending Inbox rows in order. A running
  session's queue stays held beyond the last steer row. `read_from_turn_id` is the
  provider turn from which a restarted Bridge reads again: the first one of this
  session that the Host recorded. The Host may not know which later items its
  timeline lacks.
- `POST /bridge/v1/inbox/ack` takes `inbox_id`, `operation_id` and the
  provider's `receipt`. The Host commits consumption and native admission
  together. Replaying the exact ACK returns `already_acked: true`.
- `POST /bridge/v1/events` takes 1 to 100 events of kind `arp`, `projection` or
  `status` and answers 204 once the batch is committed. `record_home` is the home
  of the session's CLI, where the Host reads the session's model calls. Applying an
  event again changes nothing, so a sender repeats what was not accepted. A
  projection replaces the item identified by its native turn and item IDs at its
  stable position. A new item goes after the one that it names in `follows`, the
  item before it in the session's record (null for the first one read), and before
  what that turn and later ones already show; a `user_message` with an `input_key` also consumes the Inbox
  item of that key.
- `GET /bridge/v1/hints` takes the binding fields as query parameters. Its SSE
  stream sends the binding and the Inbox watermark on connection, commit wakeups
  and periodic reconciliation. On reconnect, re-scan pending Inbox from 0.

Errors include `code` and `message`. A malformed request returns 400, an
invalid token 401, and a binding that is not active 403. A conflicting ACK, a
cursor past the Inbox (`cursor_gap`) and an event whose turn, receipt or status
the Host cannot record (`event_rejected`) return 409. An item that only the timeline
refuses is accepted: the chat says that it is missing, and sending it again shows it. On `cursor_gap`, restart the sweep from 0.

## Admission and revocation

A binding begins when the session calls `claim_identity` on
[`/mcp/local`](../external_mcp/README.md#local-bridged-mcp). The Bridge finds it
on its next poll of `/bridge/v1/bindings`; nothing is confirmed or paired.

`POST /bridge/admin/revoke` with `binding_id` and the Host user bearer ends the
binding: the hint stream closes, the Bridge stops serving the session and its
`caller` is refused. The Agent and its history stay. If the session claims
again, it gets a new Agent.
