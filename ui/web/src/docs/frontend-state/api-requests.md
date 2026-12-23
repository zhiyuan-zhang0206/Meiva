# Browser API requests

## Layout (`ui/web/src/lib/transport`)

`host/` is the host's Chat API client: `api.ts` (`createHostApi`,
the `Api` object with its nested `liveChat`, `nodeSchedules` and `nodeStatus`
clients), `live.ts` and the `*-wire.ts` decoders, `live-stream.ts` (the
conversation event stream) and `host-files.ts` (workspace files and uploads).
`api-error.ts` is the one refusal type. The files at the top are what the rest of
the app imports.

Route paths and prefixes come from
`lib/contracts/constants-generated.ts` (owned by
`meiva_meta_harness/browser_http/contracts/routes.py`), and the decoders validate with the generated
AJV validators compiled from the same OpenAPI components as `types-generated.ts`.
They keep only semantic reducers (uniqueness, ordering, row skipping and
endpoint-specific scope); the owner table is
[Wire contracts and their owners](../../../../../docs/conventions/architecture/wire-contracts.md).

## Ports and the composition root

`transport.ts` defines the ports: `HttpTransport` (one same-origin `fetch`),
`PagePort` (page visibility and focus events, a diagnostics sink) and
`KeySource` (operation-key entropy). `system-transport.ts` is the only module
that builds them from real globals. `app/app-shell.tsx` builds the app's one
client with `createHostApi(systemHttpTransport(), …)`, and
`components/shell/providers.tsx` hands it to `ApiProvider` and the page port to
`PageProvider`. The root takes them as inputs, so a test composes the same tree
with its own.

Every reader takes what the root hands down: components and hooks call `useApi()`
or `usePage()`, which throw outside their provider. The live roster and the
selected conversation's view reach the home route through `useLiveChatView()`,
provided by `app/live-conversation/index.tsx`.

The browser authenticates before fetching the live roster. The query refreshes
every five seconds while visible and on focus. A poll says nothing about what it
did not answer:

- A successful snapshot replaces the rows and action grants of every Host that
  answered. For a Host named in `unavailable_hosts` the page keeps its own rows
  from the last read; for Agents it never read, such as after a reload, it takes
  the rows the serving Host remembers, which carry no activity and say when that
  Host last answered. The sidebar marks both, and `unavailable_hosts` is shown
  above the current conversation.
- A failed request (timeout, 5xx, dropped connection) keeps the whole last
  snapshot and its grants, and shows a retry action.
- A 401 or 403 revokes them: rows, grants and staged attachments are dropped.

The sidebar, the open conversation and its in-flight uploads therefore survive a
missed poll. A slow Host is routine: it misses the shared pull deadline while it
is busy, for example while it receives an upload.

A selected conversation omitted from the plain roster is requested with
`?focus=<alias|uuid>`, which includes hidden workers. A successful focused read
whose owning Host answered without it confirms that the conversation is
unavailable; its staged attachments are dropped.

## Test boundary

`lib/transport/tests/fake-api.tsx` is the suite's fake transport: the client's
whole surface built from `createHostApi`, every call a `vi.fn()` (nested
clients included). A test answers the calls it cares about and renders under
`ApiTestProvider` (or `renderWithApi` from `test-support/render.tsx`); an
unanswered call rejects with its own name. No test replaces the transport module.

A bare `render()` of a component that reads the transport throws `useApi must be
used inside <ApiProvider>`: that is the design, not a regression -- the message
names the missing provider, and the fix is to render under one with a fake.

## Retryability and the panel's words

`ApiError` keeps the envelope's `code` and `retryable`. A reader chooses what to
say from those, not from the status: a refusal the server named is permanent for
that request, so only a retryable answer may ask for a retry, and one that fails
without an answer at all (a dropped connection) keeps that advice. The shared
context panel reads it this way: a refusal the host did not call retryable is
reported as unreadable, anything else as unavailable.
