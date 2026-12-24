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
- State rules live in `src/docs/frontend-state/frontend-state.md` and
  `src/docs/frontend-data-flow/frontend-data-flow.md`; layout and component
  contracts live in `src/docs/frontend-components/frontend-components.md`.

## Host-local Chat

The Chat at `/` uses the Node gateway for host-local conversations. Forward
same-origin `/api/*` to the Node gateway. For a standalone Next preview, set
`MEIVA_NODE_GATEWAY_URL` to the preview host's origin. The host keeps the separate
loopback host token.

A browser on the host itself, at its local address, opens straight into the
app: `auth/check` answers that it is signed in, so the login page does not appear.
A configured public name signs in with that token
([who has to sign in](../../docs/conventions/data/reachability-and-credentials.md#a-browser-on-this-computer-needs-no-login)).

## Development

```bash
pnpm install --frozen-lockfile
MEIVA_NODE_GATEWAY_URL=http://127.0.0.1:<browser_port> pnpm run dev  # http://localhost:3000
```

`<browser_port>` is `deploy.browser_port` of the Host's `host.json`. Without the variable nothing
forwards `/api`. Start that Host with `--browser-origin http://localhost:3000`.

Repo rules (AGENTS.md, repo root) apply — layout-contract classes must go
through `src/lib/layout/layout.ts` primitives (eslint-enforced).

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
