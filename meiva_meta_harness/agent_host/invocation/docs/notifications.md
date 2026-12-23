# Host notification snapshots

Desktop notifications are derived state: the host keeps no notification table, outbox, cursor or
delivery id. `HostNotifications` (`host_runtime/notifications/snapshot.py`) computes one
`NotificationSnapshot` (`meiva_meta_harness/browser_http/notification_wire.py`) from durable per-Agent state on
every read:

- **Open questions:** one notification per open `host_questions` row, tagged
  `question:<agent UUID>:<question id>`, with the question title as `subject` and the Agent's
  display name as `body`; `read_open_questions` in `interactions/questions.py` is the shared read
  used by the questions route and the snapshot.
- **Unread output:** one notification per Agent whose newest publication timeline sequence is newer
  than its `publication_read_state.seen_seq`, tagged `unread:<agent UUID>`, with the newest public
  reply's `unread_preview` as `body`. Manual unread (`MarkChatUnread`) is a UI marker and never
  creates or clears this notification. The latest reply resolves through the existing
  `ProjectionReader.read_latest_reply`, including Meiva Harness checkpoints, external harness
  records, CLI turns and inline publications.

Only Agents shown in Chat are eligible: shown to the user (`shown_to_user` in `chat_view.py`: the
user's own Hide or Unhide, else the birth value) and currently active on the host (the live local
roster, so births, archives and placement changes appear on the next snapshot). A born-hidden Agent
the user has not shown is skipped; its database is reopened only after it changes. An Agent whose database cannot be read is logged and skipped; the other
Agents still serve the snapshot.

The Agent's display name is `peer.agent_label.display_name(agent, alias, label)`, the same
`#<alias> · <label>` / `#<alias>` / label / UUID form the console uses. Preview text is cached per
`(agent, latest_publication_seq)` in memory; an unresolved preview (`None`, for example a missing
public reply or a transient placement change) is retried on the next read instead of being cached.

## Routes

- `POST /host-local/notifications` on the host-local route map accepts a strict empty JSON object
  and returns the `NotificationSnapshot` JSON. The host root constructs `HostNotifications` with
  the live roster, birth facts, labels, aliases and projection reader, and wires its
  `local_snapshot` callback into the host's `UserRelay`.
- `GET /api/notifications` on the Browser HTTP listener returns that same JSON snapshot behind the
  normal Browser HTTP session gate. The native notification bridge reads it with authenticated
  `fetch` (`X-Meiva-Browser-Origin` and credentials) when it starts and when the Agent list stream
  says `changed: notifications`; there is no poll loop.
- `POST /host-local/user-peer-notifications` on the private peer listener serves this host's
  local snapshot to another known cluster host. The wire shapes live in
  `fleet/user/user_wire.py`; `UserRelay.routes()` owns the route table, and
  `serve_peer_worker` registers it on the private peer listener. `UserRelay.receive_notifications`
  parses `PeerNotificationsRequest(ingress)` with its own strict request model (not the
  directory request), requires the cluster token and another known cluster host, answers
  `PeerNotificationsReply(node, notifications)` with `PeerErrorReply` refusals within the
  shared peer reply limit, and is absent from the public health and Browser HTTP listeners.
  The callback is `local_snapshot`, so a peer answer never recurses into that peer's own peers.

## Multi-host snapshots

The ingress Host reads its peers in parallel under a shared 4-second deadline.
Each response contains only the current local and responding peer snapshots.
`unavailable_hosts` names peers whose current read failed. The ingress merges
local notifications first, then peers in Host ID order, keeping the first
notification per tag and reporting conflicting tags in the log.

Concurrent readers of one Host share its short local snapshot cache and
publication-versioned previews. Each cluster snapshot performs its own fan-out.
