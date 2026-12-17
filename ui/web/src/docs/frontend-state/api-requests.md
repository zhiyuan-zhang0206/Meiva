# Browser API requests

## Layout (`ui/web/src/lib/transport`)

`frozen-chat/` is the host's Chat API client: `api.ts` (`createFrozenChatApi`,
the `Api` object with its nested `liveChat`, `nodeSchedules` and `nodeStatus`
clients), `live.ts` and the `*-wire.ts` decoders, `live-stream.ts` (the
conversation event stream) and `host-files.ts` (workspace files and uploads).
`api-error.ts` is the one refusal type. The files at the top are what the rest of
the app imports.

## Ports and the composition root

`transport.ts` defines the ports: `HttpTransport` (one same-origin `fetch`),
`PagePort` (page visibility and focus events, a diagnostics sink) and
`KeySource` (operation-key entropy). `system-transport.ts` is the only module
that builds them from real globals. `app/app-shell.tsx` builds the app's one
client with `createFrozenChatApi(systemHttpTransport(), …)`, and
`components/shell/providers.tsx` hands it to `ApiProvider` and the page port to
`PageProvider`. The root takes them as inputs, so a test composes the same tree
with its own.

Every reader takes what the root hands down: components and hooks call `useApi()`
or `usePage()`, which throw outside their provider. The live roster and the
selected conversation's view reach the home route through `useLiveChatView()`,
provided by `app/live-conversation/index.tsx`.

In live-only Node Chat, the browser cookie check establishes the session before
the agent roster loads. Live Chat's query fetches the roster and installs the
verified grants for per-agent actions. Transient failures back off and keep
the open conversation and its verified grant. The retry notice appears when
Chat has no roster yet or its selected conversation is unavailable. A partial
response keeps omitted rows and grants for nodes named in `incomplete_nodes`.
An authoritative omission or roster refusal clears the affected grants. A 401
invalidates the browser session.

An opened conversation the plain roster does not list (a hidden worker, opened
by alias or UUID) is requested again with `?focus=<alias|uuid>`; the hosts list
that one Agent even when it is hidden, and the focus stays on the request while
the conversation is open. If no host lists it within `LIVE_FOCUS_WAIT_MS`
(15 s), loading ends and the view reports the conversation unavailable, even
while a node stays in `incomplete_nodes`.

## Test boundary

`lib/transport/tests/fake-api.tsx` is the suite's fake transport: the client's
whole surface built from `createFrozenChatApi`, every call a `vi.fn()` (nested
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
