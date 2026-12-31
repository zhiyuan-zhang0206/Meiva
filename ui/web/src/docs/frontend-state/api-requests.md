# Browser API requests

## Layout (`ui/web/src/lib/transport`)

`host/` is the host's Chat API client: `api.ts` (`createHostApi`,
the `Api` object with its nested `liveChat` and `nodeStatus`
clients), `live.ts` and the `*-wire.ts` decoders, `live-stream.ts` (the
conversation event stream) and `host-files.ts` (workspace files and uploads).
`api-error.ts` is the one refusal type. The files at the top are what the rest of
the app imports.

Route paths and prefixes come from
`lib/contracts/constants-generated.ts` (owned by
`mmhr/browser_http/contracts/routes.py`), and the decoders validate with the generated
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

The browser authenticates before opening the
[Agent list stream](../frontend-data-flow/frontend-data-flow.md#the-held-agent-list).
The page shows what the Hosts say now and keeps no rows for a Host that is silent:

- A Host that stops answering is named in `unavailable_hosts`. Its rows go and
  attachments staged for its Agents stay. The roster supplies those names to
  native Settings when opened. New Agent shows availability in its machine picker.
- A conversation already open on such an Agent stays on the row last seen: what was
  read remains on screen, nothing more is asked, its run state is unknown, and a send
  fails as not reaching the machine. The row is let go once its Host answers without it.
- A failed stream (dropped connection, 5xx, silence) keeps the rows and their action
  grants, shows a retry action and reconnects.
- A 401 or 403 revokes them: rows, grants and staged attachments are dropped.

A conversation at an address the list does not have is named on the stream with
`?focus=<alias|uuid>`, which includes hidden workers. Its own Host answering such a
stream without it confirms that the conversation is unavailable; its staged
attachments are dropped.

Every request about a row carries `host`, the Host that listed it, which the serving
Host asks first. A write's receipt carries `applied` (that Host and how far it had
written). The optimistic value stands until the list says that Host's rows reach that
far, or a new whole list arrives; values are never compared.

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
