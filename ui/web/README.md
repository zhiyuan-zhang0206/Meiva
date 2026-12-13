# Meiva frontend

The Meiva cluster's web UI — Next.js 16 (App Router, Turbopack) + React 19 +
Tailwind 4 + shadcn/ui (Radix primitives). It is the user-facing control
surface for the Meiva agent cluster: per-agent chat timelines and system control
and settings.

## How it talks to the backend

- SSE keeps Query read models live for visible pages, with a global stream,
  selected-agent subscriptions and a separate alerts stream. HTTPS can share
  transports across pages; authoritative snapshots repair lifecycle state.
  See [frontend data flow](src/docs/frontend-data-flow/frontend-data-flow.md).
- The legacy frontend connects to the gateway directly during development
  (`API_BASE` resolution in `src/lib/transport/api.ts`), or via the same-origin
  production reverse proxy.
- State rules live in `src/docs/frontend-state/frontend-state.md` and
  `src/docs/frontend-data-flow/frontend-data-flow.md`; layout and component
  contracts live in `src/docs/frontend-components/frontend-components.md`.

## Owner-local Chat

The Chat at `/` uses the Node gateway for owner-local conversations when
configured for that backend. Forward same-origin `/api/node/*` to the Node
gateway. For a standalone Next preview, set `MEIVA_NODE_GATEWAY_URL` to the
preview gateway's origin. The gateway keeps the separate loopback owner token.

## Development

```bash
pnpm install --frozen-lockfile
pnpm run dev        # http://localhost:3000 (gateway expected on :8000)
```

Repo rules (AGENTS.md, repo root) apply — layout-contract classes must go
through `src/lib/layout.ts` primitives (eslint-enforced), and the jsdom +
Playwright layout-invariant layers share `LAYOUT_INVARIANTS`.

## Checks

```bash
pnpm exec vitest run    # unit + component tests
pnpm run lint           # errors and warnings fail; no warning exemptions
pnpm exec tsc --noEmit  # type check
pnpm run build:analyze  # optional local Webpack bundle report
```

Locally, run eslint and vitest on the paths you changed (`pnpm exec eslint <files>`,
`pnpm exec vitest related --run <files>`) and `pnpm exec tsc --noEmit` once after your last edit;
the project-wide `vitest run` and `pnpm run lint` belong to CI (see
[the testing guide](../../docs/conventions/testing.md)).
