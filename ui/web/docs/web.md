# Frontend

## What it is

Meiva frontend subsystem—Next.js 16 web interface for fleet supervision, agent conversations and cluster configuration. All source code is in `ui/web/src/`.

Agents have two work statuses, `running` and `idling`. The gateway exposes
machine reachability separately as `liveness_state`. The sidebar uses
`display_to_user` for visibility. Hidden cards are discoverable by search,
can be shown in the sidebar through Settings, and can be opened by ID.

All four harnesses share the same empty conversation: a blank timeline and a
composer that invites the first message. Native session context remains in
the conversation once the timeline contains it.

The schedules control page presents trigger kind and next fire, creates declarative
triggers, and filters system, agent-owned, and completed rows. Declarative output is
read from the schedule's `latest.log`; compatibility daemon rows retain their
session-backed controls and log source.

**Role assignment**: gateway side (pure agent-runner does not run it)—Next.js server is a `frontend` session from `build_services` (not in `_AGENT_RUNNER_ONLY_SESSIONS`), roster derived by `services/supervision/roster/spec.py:services_for_capabilities` by capability; callers import its actual definition owner.

## Browser security boundary

`src/proxy.ts` makes application rendering request-bound and emits one
nonce-based Content Security Policy on both the forwarded request and the
browser response. Next.js uses the forwarded policy to nonce framework scripts;
the browser receives that same per-request policy. `next-themes` receives the
same nonce for its theme bootstrap script. The policy builder at
`src/lib/content-security-policy.ts` permits the frontend origin, the configured
gateway HTTP and WebSocket origins, and no broad protocol sources. Grafana is served through the configured gateway; `frame-src` therefore permits
the frontend and configured gateway origins only. Production permits
`'unsafe-inline'` only through CSP3's `style-src-attr`, because dynamic layout
attributes require it; `script-src` remains nonce-only with no unsafe directive.

`NEXT_PUBLIC_API_BASE` supplies an explicit gateway origin. Without it, converge
supplies `NEXT_PUBLIC_GATEWAY_PORT` and the proxy combines that port with the
browser-facing host. The gate preserves the browser's `Host` and any
`X-Forwarded-Host` / `X-Forwarded-Proto` while proxying to Next.js. A TLS
terminator must overwrite both forwarding headers with the public origin before
the gate; direct/private-network access instead uses the preserved `Host`.
Use lowercase `http` or `https` for `X-Forwarded-Proto`; the frontend normalizes
other casing before deriving the CSP origin.
The gate also relays the CSP and the static browser-security headers on the
response, which is the public browser boundary.

## Native shell (explicitly non-core)

`ui/app/` is a thin Tauri 2 native host shell for macOS and Android. It loads
this frontend from the gate and adds only platform behavior (window/tray,
desktop auto-login/updater, Android onboarding, Keystore auto-login, and
event-driven local notifications) across the typed `window.__MEIVA_APP__` bridge
(`src/components/app/bridge.ts`). The web console remains the universal body and
the shell remains non-core. Node: [Meiva App](../../app/docs/app.md).

## Plugin status card declarations

The console reads plugin-declared status cards (`contributions.ui.stats` and
`contributions.ui.statsFace`) from `GET /api/ui/contributions` and joins them
against runtime `plugin_stats` rows in the sidebar Status popover. No plugin
JavaScript, custom pages, nav icons, or theme packs enter the web console.

## Formatting

No prettier: there is no dependency, config, or CI gate for it, and the tree was
never formatted to its defaults (553 of 611 files under `src/` differ from them).
Style is held by eslint + tsc + vitest. `ui/web/.prettierignore` ignores `src/`
so an ad-hoc `npx prettier --write` cannot rewrite the tree as a side effect of
an unrelated change. To check the premise before trusting it: `grep -c prettier
ui/web/package.json` answers 0, and neither this package nor the repository root
carries a `.prettierrc*` or `prettier.config.*`.

## Sub-concepts

- [Src](../src/docs/src.md)
