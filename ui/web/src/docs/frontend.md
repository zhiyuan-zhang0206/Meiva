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
/fleet                        Fleet supervision view — agent relationship graph
/login                        Login page
/shell/[agentId]/[sessionId]  Terminal session (session backend proxy)
/control                      Compatibility route — opens `/` with the floating Settings modal (`SettingsModalHost`) at the requested `#hash` / `?schedule=<id>`
                              Settings modal groups: Preferences (General), Manage (Schedules/Skills/Plugins/MCP), System (Status/Advanced/Guide/App). Only the selected category mounts; zero background polling when closed.
                              Section components remain reachable as bare routes: control/{guide,config,display,schedules,inventory,skills,status}/page.tsx
                              inventory/page.tsx exports PluginsInventory/McpInventory (shared /api/inventory query) as Plugins+MCP sections
/insights                     Compatibility route — redirects to `/` with Settings modal open on System → Status (compact Machines table + exception-only service health + Grafana Metrics/Alerts links; 15s poll active only while open on Status).
                              insights/status renders StatusPanel directly; insights/{ops,alerts} forward to /insights.
/insights/run/[agentId]       Run-level tracing view — a direct, shareable linear turn track for one agent (back link returns to `/`), with prioritized event connectors and click-through turn details (time, usage, cost, model, execs, anomalies). It reads the gateway's bounded run session, offers explicit start/end and zoom windows, requests one-hour buckets up front for explicit windows of at least six hours, and switches after a turn response above 400 rows.
/control#skills               Installed skills read-only table: name/layer origin (core=repo|plugin|machine=user|untracked)/enabled/local drift (GET /api/skills, single-machine gateway local read)
```

## Core principles

- **SSE first**: timeline/token fold events locally; agent and page events trigger Query repair with no polling. Snapshot-only surfaces poll only while visible/enabled and share a page-level cadence where they have multiple consumers.
- **No optimistic write**: state changes await SSE event confirmation; lifecycle actions only flip `isPending`.
- **Single writer**: each cache/flag has exactly one writer.

## Deeper topics

- [Provider composition](provider-composition.md) — root provider tree (`QueryClient`, `EventStreamProvider`, fold owner, root hosts, `VisualViewportHeightSync`)
- [Mobile, tablet and coarse-pointer UX](mobile-and-tablet-ux.md) — orthogonal geometry vs. input/viewport physics contract across phones, iPads, and WebKit
- [State management](frontend-state/frontend-state.md) — three mechanisms division of labor + per-thread timeline cache + timeline view anchor
- [Data flow](frontend-data-flow/frontend-data-flow.md) — dual SSE Provider architecture + hook directory
- [Components](frontend-components/frontend-components.md) — chat view / Fleet view / settings page components
- [Loading states](frontend-components/loading-states.md) — the one loading indicator (a bare turning ring), no loading sentence, no skeleton

## Entry points

- `ui/web/src/app/layout.tsx` — root layout
- `ui/web/src/app/page.tsx` — homepage (HomePage → HomeShell → HomeContent)
- `ui/web/src/components/shell/providers.tsx` — Provider composition + QueryClient
- `ui/web/src/lib/state/store.ts` — Zustand store (pure UI + cluster coordination, not persisted)
- `ui/web/src/lib/timeline/timeline-store.ts` — Zustand store (SSE-driven timeline state, independent from `store.ts`)
- `ui/web/src/lib/transport/useEventStream.tsx` — SSE Provider
