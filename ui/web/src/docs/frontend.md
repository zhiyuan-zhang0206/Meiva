# Frontend UI

Meiva's web user interface — Next.js 16 (App Router) + React 19 + Tailwind CSS 4 + shadcn/ui (Radix). Runs on port 3000 and reads the host's same-origin Chat API (see below).

## Tech stack

| Layer | Selection |
|---|---|
| Framework | Next.js 16 (App Router) |
| UI | React 19 |
| Styling | Tailwind CSS 4 |
| Component library | shadcn/ui (Radix primitives) |
| Font | Inter + Geist Mono |
| Theme | next-themes (class strategy, follow system) + explicit `color-scheme` meta/CSS; the palettes are [colours and the dark palette](frontend-components/palette.md) |
| Server data | TanStack React Query |
| Real-time comms | `fetch` streaming of the selected conversation's `text/event-stream` |

## Pages / Routes

```
/                             Chat view — sidebar + timeline + composer (homepage)
/login                        Login page
```

The web UI has no Settings modal. Inside a native app shell (`macos` or `android`), the sidebar footer Settings icon and `Cmd/Ctrl + ,` (`AppSettingsShortcut`) call the app bridge's `openSettings()` directly.

The web UI has one transport: the host's same-origin Chat API
(`lib/transport/host/`), reached through the `MEIVA_NODE_GATEWAY_URL`
rewrite. The sign-in form
accepts the local Node access token in the password field. The username can
remain blank. The token stays in memory.
The original sidebar and composer open conversations on any cluster host using
the live roster row (called a grant in the client code) that host reports. Links
can select a current UUID or a verified legacy number in `/?agent_id=`. Each live
request names the row's Agent and the serving Host relays it to the hosting Node. Empty rosters and empty live
timelines work without an archive.

A Host can include earlier completed messages at the end of its normal
timeline. The Chat page shows the newest slice of those messages before the
first live turn when the oldest live page loads. The existing earlier-message
control continues through the prior pages with the Host's separate opaque
cursor. A refresh reads the loaded page count again, following the cursors from the fresh head.
Earlier message identifiers belong to display and never become inbox cursors
or operations.

The title and sidebar show current labels and approved parent links when
configured. The title bar opens Shared context. Its own controls switch
between Shared context and Inspector even with an empty conversation.
The document tab reads `to_user.md` from the active,
authorized Host for the selected Agent. The visible document refreshes when
the panel or tab opens, when the window regains focus, and when live Chat
reports changes. A short refresh interval while the document is visible also
picks up edits made outside a Chat turn. Inspector shows current configuration and machine information and reports when
activity data is unavailable.

## Core principles

- **Stream hints, Query reads**: the selected conversation's stream carries drafts and change hints; durable state is always refetched through Query. The Agent list is pushed over its own stream. Nothing polls: a surface reads when it opens and again when a stream says that what it shows changed.
- **Single writer**: each cache/flag has exactly one writer.

## Deeper topics

- [Provider composition](provider-composition.md) — root provider tree (`QueryClient`, root hosts, `VisualViewportHeightSync`)
- [Mobile, tablet and coarse-pointer UX](mobile-and-tablet-ux.md) — orthogonal geometry vs. input/viewport physics contract across phones, iPads, and WebKit
- [State management](frontend-state/frontend-state.md) — three mechanisms division of labor + timeline view anchor
- [Data flow](frontend-data-flow/frontend-data-flow.md) — the held Agent list, conversation stream, attachments + hook directory
- [Components](frontend-components/frontend-components.md) — chat view / settings page components
- [Loading states](frontend-components/loading-states.md) — the one loading indicator (a bare turning ring), no loading sentence, no skeleton

## Entry points

- `ui/web/src/app/layout.tsx` — root layout
- `ui/web/src/app/page.tsx` — homepage composition root (HomePage → HomePageRoot → HomePageWiring → `home-view.tsx`)
- `ui/web/src/components/shell/providers.tsx` — Provider composition + QueryClient
- `ui/web/src/lib/state/store.ts` — Zustand store (pure UI + cluster coordination, not persisted)
- `ui/web/src/lib/transport/host/` — the host transport
- `ui/web/src/app/live-conversation/` — live roster, selected conversation view and stream
