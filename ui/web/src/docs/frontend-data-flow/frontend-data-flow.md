# Frontend Data Flow

Server data enters the UI through React Query, read from the host over the
host transport (`lib/transport/host/`, built by `createHostApi`
and provided through `ApiProvider`; see [Browser API requests](../frontend-state/api-requests.md)). Every request
is relative to the page's own origin.

Browser route paths, the operation-key prefix, usage windows and the live
cursor pattern are imported from
`lib/contracts/constants-generated.ts`, generated from their backend owners
(`mmhr/browser_http/contracts/routes.py` and siblings). Response and request shapes
are validated with the generated runtime validators in
`lib/transport/host/wire-validators-generated.cjs`, compiled from the same
OpenAPI components as `types-generated.ts`; the transport keeps only semantic
reducers on top. See
[Wire contracts and their owners](../../../../../docs/conventions/architecture/wire-contracts.md).

## The held Agent list

A page holds one stream of the Agent list to its own Host, separate from the
conversation stream (`lib/transport/host/live-list.ts`). Nothing polls. The Host
asks the others while a page holds the stream
([Fleet](../../../../../mmhr/fleet/README.md)).

- The first frame is the whole list, later ones the changed and removed rows, the
  Hosts that are unreachable or not heard yet, and each Host's change count and
  release. `changed` frames say that notifications, schedules or stored
  subscription balances differ; their readers read them again.
- The stream is held while some reader wants it: the live view while the page is
  visible, the balances while they are on screen in a
  visible page, and the native notification bridge for as long as it runs, hidden or not.
- A stream that ends or fails is reopened, backing off from 1 to 30 seconds; 25
  seconds of silence count as a failure. The rows stay until the new whole list
  arrives, and rows of a Host the new stream has not heard yet stay until it is.
- A hidden Agent that is open is named on the stream (`?focus=<alias|uuid>`),
  which reopens it.

## Selected conversation stream

`useLiveStream` opens the selected conversation's stream (`/api/agents/{agent}/stream`) from the
revision of the last tail read. Frames are validated with the generated `TimelineStreamFrame`
validator:

- `item_upsert` carries a whole row, `item_delta` text appended to a streaming one.
- `run_state` says whether the agent runs, and in which turn. The host sends it first on every
  stream and again on each change, so a page that reconnects, also after a host restart, is
  corrected by the first frame.
- `questions_steps` names the open questions and the time of the last change to the steps. The host
  sends it at the same moments as `run_state`. It has no contents, because open questions can be
  larger than a frame may be: the page reads the questions or the steps again when it holds others
  (`app/live-conversation/questions-steps.ts`).
- `file_changed` names one of the files the stream was asked to watch, by its place in the request,
  without content; the page reads that file again.
- `resync` ends the stream. The next tail snapshot replaces the retained pages
  and their paging cursor, then the page reconnects from its revision.

The files on show are named on the stream (`?watch=<JSON>`, at most two: a file target
`{path, source_item_id, via}` or `{"document":"to-user"}`; `lib/context/watched-files.ts`). The
Agent's Host resolves each as a read of it would and watches its directory while the stream is
open; a file it could not read is not watched. Every new stream first reports each watched file
once, so a change made before the watch stood, or while no stream was open, is not missed. Other
files on show reopen the stream from the last revision, which leaves the conversation as it is.

When a turn starts or ends, a record is written, or a question or the steps change, the host reads the rows the stream has not
carried yet from the agent's database and sends those too. No row depends on having been
published one by one.

The page holds one run state per conversation (`CachedTimeline.run`). Working, the Stop button
and the open agent's rows in the sidebar and the inspector all read it. A tail read sets it only
when no `run_state` frame arrived while the read was in flight.

The stream sends a heartbeat during quiet periods. A malformed frame, a transport failure or 25
seconds without activity closes it, and the browser reconnects, backing off from 1 to 30 seconds.

Only a visible page holds a stream. Over HTTP/1.1 a browser opens six connections per site for all
its tabs together, so six open streams would leave none for any other request. A page that becomes
hidden closes its stream. When it is shown again it resumes from the last revision it received, and
the host sends the changed rows, the text written so far and the current state. System
notifications do not use the conversation stream. A visible window holds the list stream as well, so
three visible windows use all six connections.

## Retained conversations

The loaded timeline of each conversation is one TanStack Query entry
(`app/live-conversation/timeline/timeline-cache.ts`): the rows, the older-page cursor, the
revision of the last tail read, and the run state. Stream frames and older pages
write into that entry. Switching back to a retained conversation renders it in
the first frame, resumes the stream from its revision and reads the tail again.
An ordinary tail read merges into the retained rows. A resync replaces the
cache even if the pages overlap, because the missing revisions may have moved
rows beyond the new tail. The retained rows stay visible until the read succeeds.
A tail read also replaces retained rows when more than a page arrived in
between or when the host's revision went back.

The newest 24 visited conversations are retained for
`CONVERSATION_RETENTION_MS` after they leave the screen. A session end clears the
query client, and the retained rows with it. A first visit, or one past either
bound, shows the loading ring until the read answers. Where a retained
conversation opens is described in
[Timeline sticky scroll](../frontend-components/timeline-view/sticky-scroll.md).

## Chat timeline pages

The selected conversation reads `/api/agents/{agent}/timeline` newest first. Every row carries
its own `timeline_key` (`inbox:<id>`, `cli:<after>:<publication>`, or an attached row's
`inbox:`/`publication:`/`native:` key). Managed rows carry a stored `timeline_seq` for ordering.
A managed inbox row with a reply also carries `publication_seq`, which advances the chat view's
`seen_seq`; a CLI turn carries only `timeline_seq`, which the chat view uses as its publication
sequence. The Host extends the managed head page through queued rows and CLI-only windows
to include available foreground context. The Host attributes steered inbox rows
to their foreground inbox via `foreground_inbox_id`. The page returns one opaque `next_cursor` (`seq1:<seq>` for managed rows, or
`attached:<binding>:<signature>:<upper>:<native>:<mmh_seq>` for attached rows) and the client
sends it back as `before` for older rows. Invalid roster and timeline rows fail the whole snapshot, including duplicate keys,
invalid identity or sequence values, and malformed cursors. Agent steps report
HTTP failures separately from a valid empty snapshot. Prior-message history keeps its separate
`before_prior_id` / `next_before_prior_id` cursor.

## Attachments

The composer stages each chosen file on the conversation's host as soon as it is
picked (`hostUploads`, `components/conversation/composer-uploads.ts`). A ready
file is sent by id with the message; a removed or abandoned one is discarded on
the host.

## Sending

A sent message is drawn at once and then replaced in place by its timeline row:
[Sending a message](optimistic-send.md).

## Hook directory

The per-hook catalog has its own node: [Hook directory](hook-directory.md).
