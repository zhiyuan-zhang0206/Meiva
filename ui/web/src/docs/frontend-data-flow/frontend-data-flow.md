# Frontend Data Flow

Server data enters the UI through React Query, read from the host over the
host transport (`lib/transport/host/`, built by `createHostApi`
and provided through `ApiProvider`; see [Browser API requests](../frontend-state/api-requests.md)). The browser API
origin is resolved by `lib/transport/gateway-origin.ts`, which also feeds the
server-rendered CSP.

## Live roster

`app/live-conversation/index.tsx` polls `/api/chat/live/agents` every 5s, or
every 1.5s while the selected conversation is missing and some node has not yet
answered. Retryable roster errors back off from 1s to 30s.

## Selected conversation stream

`useLiveStream` (`app/live-conversation/use-live-stream.ts`) holds one
`text/event-stream` request per selected conversation
(`/api/agents/{agent}/stream`, parsed by `live-stream.ts`).
Frames are `reset`, `timeline_head`, `steps_updated` and `runtime_draft`:

- `timeline_head` and `reset` refresh the timeline head (refreshes are
  coalesced);
- `steps_updated` refetches the work steps;
- `runtime_draft` folds streamed text into per-block drafts that render as
  partial rows until the durable timeline carries them.

A stream idle for 45s is closed. Lost connections reconnect with capped backoff
(1s doubled to 20s) and refresh the head on reopen; 401/403/404/405/409 do not
reconnect.

## Chat timeline pages

The selected conversation reads `/api/agents/{agent}/timeline` newest first. Every row carries
its own `timeline_key` (`inbox:<id>`, `cli:<after>:<publication>`, or an attached row's
`inbox:`/`publication:`/`native:` key). Managed rows carry a stored `timeline_seq` for ordering.
A managed inbox row with a reply also carries `publication_seq`, which advances the chat view's
`seen_seq`; a CLI turn carries only `timeline_seq`, which the chat view uses as its publication
sequence. The page returns one opaque `next_cursor` (`seq1:<seq>` for managed rows, or
`attached:<binding>:<signature>:<upper>:<native>:<mmh_seq>` for attached rows) and the client
sends it back as `before` for older rows. Prior-message history keeps its separate
`before_prior_id` / `next_before_prior_id` cursor.


## Attachments

The composer stages each chosen file on the conversation's host as soon as it is
picked (`hostUploads`, `components/conversation/composer-uploads.ts`). A ready
file is sent by id with the message; a removed or abandoned one is discarded on
the host.

## Hook directory

The per-hook catalog has its own node: [Hook directory](hook-directory.md).
