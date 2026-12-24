<!-- BEGIN:nextjs-agent-rules -->

# This is NOT the Next.js you know

This version has breaking changes — APIs, conventions, and file structure may all differ from your training data. Read the relevant guide in `node_modules/next/dist/docs/` (resolved from this file's directory; in monorepos the `next` package may not be visible from the repo root) before writing any code. Heed deprecation notices.

This block is written and re-added by `next dev` — verify at `node_modules/next/dist/server/lib/generate-agent-files.js`. Removing it from a diff only re-creates the uncommitted change; committing it with your work keeps the tree clean.

<!-- END:nextjs-agent-rules -->

# Stack policy

Stay on the shadcn / Radix / Tailwind mainstream. Do not add headless
component libraries outside that ecosystem: a library that looks maintained may
not have been through real-iPhone-Chrome shake-out. The decision record
`docs/decisions/frontend/ui/2026-05-25-frontend-radix-stack.md` carries the rule
for evaluating any future candidate.

# State management

Three mechanisms, one job each: **TanStack Query** = all server data read from
the host; **Zustand** (`lib/state/store.ts`) = client selection (nothing
persisted); **localStorage** = ONLY ephemeral per-device selections (last-viewed
agent, context panel open, panel split ratios) — never a durable preference. Don't
mirror server data into Zustand; don't persist a preference to localStorage
(`lib/auth/localstorage-policy.test.ts` enforces the allowlist); one writer per
cache/flag. Full boundaries in
[`ui/web/src/docs/frontend-state/frontend-state.md`](src/docs/frontend-state/frontend-state.md).
