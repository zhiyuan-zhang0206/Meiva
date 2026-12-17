# Frontend UI

Meiva's web user interface — Next.js 16 (App Router) + React 19 + Tailwind CSS 4 + shadcn/ui (Radix). Runs on port 3000, browser **directly connects** to Gateway API (`<host>:8000`, `credentials: include` with session cookie), does not go through Next.js rewrites proxy (Turbopack dev proxy buffers SSE).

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
| Real-time comms | EventSource (SSE) |

## Pages / Routes

```
/                             Chat view — sidebar + timeline + composer (homepage)
/login                        Login page
/control                      Compatibility route — opens `/` with the floating Settings modal (`SettingsModalHost`) at the requested `#hash` / `?schedule=<id>`
                              Settings modal groups: Preferences (General), Manage (Schedules/Skills/Plugins/MCP), System (Status/Advanced/Guide/App). Only the selected category mounts; zero background polling when closed.
                              Section components remain reachable as bare routes: control/{guide,config,display,schedules,inventory,skills,status}/page.tsx
                              inventory/page.tsx exports PluginsInventory/McpInventory (shared /api/inventory query) as Plugins+MCP sections
/control#skills               Installed skills read-only table: name/layer origin (core=repo|plugin|machine=user|untracked)/enabled/local drift (GET /api/skills, single-machine gateway local read)
```

A Node installation can serve the original Chat homepage with `MEIVA_NODE_CHAT=1`
and the same-origin `MEIVA_NODE_GATEWAY_URL` rewrite. The existing sign-in form
accepts the local Node access token in the password field. The username can
remain blank. The token stays in memory.
The original sidebar and composer open conversations on any cluster host using
the live roster row (called a grant in the client code) that host reports. Links
can select a current UUID or a verified legacy number in `/?agent_id=`. Each live
request carries the row's generation and the gateway relays it to the hosting Node. Empty rosters and empty live
timelines work without an archive.

A Host can include earlier completed messages at the end of its normal
timeline. The Chat page shows the newest slice of those messages before the
first live turn when the oldest live page loads. The existing earlier-message
control continues through the prior pages with the Host's separate opaque
cursor. Live refreshes keep the already read pages for the same cursor window.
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

- **SSE first**: timeline/token fold events locally; agent and page events trigger Query repair with no polling. Snapshot-only surfaces poll only while visible/enabled and share a page-level cadence where they have multiple consumers.
- **No optimistic write**: state changes await SSE event confirmation; lifecycle actions only flip `isPending`.
- **Single writer**: each cache/flag has exactly one writer.

## Deeper topics

- [Provider composition](provider-composition.md) — root provider tree (`QueryClient`, `EventStreamProvider`, fold owner, root hosts, `VisualViewportHeightSync`)
- [Mobile, tablet and coarse-pointer UX](mobile-and-tablet-ux.md) — orthogonal geometry vs. input/viewport physics contract across phones, iPads, and WebKit
- [State management](frontend-state/frontend-state.md) — three mechanisms division of labor + per-thread timeline cache + timeline view anchor
- [Data flow](frontend-data-flow/frontend-data-flow.md) — dual SSE Provider architecture + hook directory
- [Components](frontend-components/frontend-components.md) — chat view / settings page components
- [Loading states](frontend-components/loading-states.md) — the one loading indicator (a bare turning ring), no loading sentence, no skeleton

## Entry points

- `ui/web/src/app/layout.tsx` — root layout
- `ui/web/src/app/page.tsx` — homepage (HomePage → HomeShell → HomeContent)
- `ui/web/src/components/shell/providers.tsx` — Provider composition + QueryClient
- `ui/web/src/lib/state/store.ts` — Zustand store (pure UI + cluster coordination, not persisted)
- `ui/web/src/lib/timeline/runtime-timeline-pool.ts` — per-agent timeline windows, runtime drafts, and sequence reconciliation.
- `ui/web/src/lib/transport/useEventStream.tsx` — SSE Provider
