# Meiva Product Feature Map

Behavior-oriented map of Meiva's 7 product surfaces: what users and operators see,
the core invariants that hold, the main source/doc entry points, and the exact
commands used to verify each surface.

Use this page to locate the right owner, doc, and verification command before
editing or reviewing a feature. Package-level design rationale stays with each
package's own `README.md` or `docs/` directory (see [documentation index](README.md)).

## 1. Web Console (`ui/web`)

Next.js 16 console served behind the host's loopback web unit and strict
nonce-based CSP (`src/proxy.ts`).

| Area | User-visible capabilities & invariants | Primary entries |
|---|---|---|
| Sidebar & Cluster Tree | Search across agents (including hidden cards), create new agents, instant fork (`201`) for idle agents and end-of-turn scheduled fork (`202`) for busy agents, nest/reparent cards, toggle sidebar visibility (`display_to_user`), inspect subscription balances and host usage in the Status popover (zero auto-refresh storms; manual refresh only, no retry storm on `429`), surface cross-host release skew indicators | [agent-sidebar](../ui/web/src/components/agent-sidebar/), [agents](../ui/web/src/components/agents/), [new-agent](../ui/web/src/components/new-agent/) |
| Conversation Timeline & Rich Content | Unified streaming and projected timeline, collapsible Work Blocks, Markdown with syntax-highlighted code/Mermaid/SVG/linked local files, unified edge-to-edge [`ImageLightbox`](../ui/web/src/components/content/image-lightbox.tsx) (2x small-raster cap, uncapped SVG, anchor zoom/pan/pinch/swipe-down, safe original download), zero-shift slot reservation for Markdown workspace images (raster + SVG) and inline uploaded image attachments, selection-to-quote popover clamped inside the viewport | [timeline](../ui/web/src/components/timeline/), [content](../ui/web/src/components/content/), [quote](../ui/web/src/components/quote/) |
| Composer, Dock & Workbench | Steer and queue sends with optimistic reconciliation and draft restoration, slash command autocomplete, chunked resumable attachment uploads (50 MiB limit), Ask cards, Steps tracker, right-hand Workbench (`to_user.md`, file tree with home `~` root sync, code line-range highlighting, directory view, opaque-origin sandboxed HTML preview with `postMessage` quoting and raw-byte downloads), Inspector context/model/cost panel | [conversation](../ui/web/src/components/conversation/), [context](../ui/web/src/components/context/), [inspector](../ui/web/src/components/inspector/) |
| Auth, SSE & Release Refresh | Cookie/session auth (30d max / 14d idle persistent SQLite sessions), single-origin `/api` proxy, SSE live updates for roster and per-agent streams with replay recovery, non-destructive Refresh banner on web release mismatch or failed Next.js chunk loads (only reloads when composer draft is safely preserved and no unsent attachments exist) | [auth](../ui/web/src/components/auth/), [connection](../ui/web/src/components/connection/), [web docs](../ui/web/docs/web.md) |

- **Verification**:
  - Static & unit tests: `pnpm --dir ui/web lint`, `pnpm --dir ui/web typecheck`, `pnpm --dir ui/web test`
  - Real Chromium Playwright driver & regression suite:
    - `.venv/bin/python -m tests.ui.browser_e2e list`
    - `.venv/bin/python -m tests.ui.browser_e2e capture --scenario all --out tmp/web-verify`
    - `.venv/bin/python -m tests.ui.browser_e2e serve --seed-media`
    - `.venv/bin/pytest -q tests/ui/browser_e2e/test_driver_cli.py tests/ui/browser_e2e/test_web_browser_e2e.py`

## 2. Native Host Shell (`ui/app`, Tauri 2 — macOS & Android)

Thin, explicitly non-core native wrapper that loads the remote Web Console and
adds OS integration via the typed `window.__MEIVA_APP__` bridge.

- **Capabilities & invariants**: macOS window/tray lifecycle, desktop auto-login
  and updater, Android onboarding, Keystore auto-login, and host-snapshot local
  notifications. The Web Console remains the universal product body.
- **Primary entries**: [ui/app README](../ui/app/README.md),
  [Meiva App docs](../ui/app/docs/app.md),
  [bridge contract](../ui/web/src/components/app/bridge.ts)
- **Verification**:
  - Bridge contract test: `pnpm --dir ui/web test -- bridge-contract`
  - Native workspace checks: `cargo test` inside `ui/app/src-tauri` (where Tauri toolchain deps are installed)

## 3. Multi-Harness Agent Runtime & Delivery (`meiva_meta_harness/agent_host`, `meiva_harness`)

Host-owned execution engine, durable SQLite state (`state/host.db` and
`state/agents/<uuid>/agent.db`), and cross-machine agent lifecycle.

- **Capabilities & invariants**:
  - Built-in `meiva` harness plus external `claude_code`, `codex`, and `antigravity` harnesses behind one host contract.
  - Queue and steer batching, single-owner writes per database, two-phase turn projection (`host_projected_turns` commit then timeline publish + `published=True`), replay and crash recovery, and read/publish-time Markdown image dimension enrichment outside SQLite transaction locks.
  - Cross-machine agent migration (`moving`), token usage accounting, and subscription/API cost tracking.
  - Invariant: the host is the sole reader and writer of its databases; external CLIs own their own transcript truth.
- **Primary entries**: [agent_host](../meiva_meta_harness/agent_host/),
  [agent docs](../meiva_harness/agent/docs/agent.md),
  [moving docs](../meiva_meta_harness/agent_host/moving/docs/moving.md),
  [markdown image probing](../meiva_meta_harness/domain/to_user/markdown_images.py)
- **Verification**:
  - Targeted suites under `meiva_meta_harness/agent_host/` and `base/lm/harness/` (e.g., `.venv/bin/pytest -q meiva_meta_harness/agent_host/invocation/host_runtime/tests/peer/test_projection_live_reads.py meiva_meta_harness/domain/to_user/tests/test_markdown_images.py base/host/boundary/tests/test_image_probe.py`)

## 4. Agent Python SDK (`meiva.*`)

Single `execute_code(code: str)` tool surface exposed to agents inside the
runtime.

- **Capabilities & invariants**: Unified `meiva.*` namespace covering `agents`,
  `ui`, `self`, `files`, `shell`, `memory`, `skills`, `mcps`, and `schedules`.
  Public entries must guard an invariant or make a frequent operation shorter or
  harder to misuse; invalid inputs and unknown enum values fail fast.
- **Primary entries**: [SDK docs](../meiva/docs/meiva.md),
  [SDK package](../meiva/),
  [SDK docstring discipline](conventions/sdk-docstring-discipline.md)
- **Verification**:
  - `.venv/bin/pytest -q meiva/tests/`

## 5. Operator & Daily CLI (`meiva`)

Settings-free CLI parser and zero-SSH lifecycle control over the resident
`meiva-root` supervisor daemon (including Rust `rust_supervisor`).

- **Capabilities & invariants**:
  - Host lifecycle via `meiva root`, `meiva start`, `meiva stop`, `meiva update` (`--hosts` / `--all`), and `meiva fleet status` over HTTP (`/root/v1/*`, zero SSH).
  - Agent and ops surfaces: `meiva agents`, `meiva schedules` (thin client of `/api/schedules`), `meiva mcp`, `meiva skill scan`, `meiva memory init`, and `meiva logs rotate` / retention.
  - Parsing stays settings-free; handlers lazy-import `cmd_*` at dispatch.
- **Primary entries**: [CLI docs](../meiva_meta_harness/cli/docs/cli.md),
  [CLI user surfaces](../meiva_meta_harness/cli/docs/user-surfaces/user-surfaces.md),
  [Rust supervisor](../meiva_meta_harness/host_root/rust_supervisor/),
  [runbook](conventions/runbook.md)
- **Verification**:
  - Python CLI tests: `.venv/bin/pytest -q meiva_meta_harness/cli/tests/`
  - Rust supervisor: `cargo test` inside `meiva_meta_harness/host_root/rust_supervisor`

## 6. Schedules, Shared Memory Pool & Built-ins (`schedules/`, `meiva_builtins/`, `meiva_meta_harness/derived/`, `meiva_meta_harness/desktop/`)

Recurring automation, durable cross-session memory, built-in capability bundles,
and desktop/browser MCP tooling.

- **Capabilities & invariants**:
  - Declarative recurring schedules with log output in `latest.log` and status surfaced through `meiva schedules` and the Dock (no dedicated Web Schedules control page).
  - Three-tier memory pool with indexing and semantic vector search (`derived/memory_indexer`, `derived/memory_search`).
  - Built-in features, lazy-loaded Markdown skills, and desktop MCPs (`browser`, `computer`, `permissions_helper`, and `rust_bridge`).
- **Primary entries**: [schedules](../schedules/),
  [built-ins docs](../meiva_builtins/docs/meiva_builtins.md),
  [skills docs](skills/skills.md),
  [MCP docs](mcps/mcps.md),
  [derived](../meiva_meta_harness/derived/),
  [desktop](../meiva_meta_harness/desktop/)
- **Verification**:
  - `.venv/bin/pytest -q meiva_builtins/tests/ meiva_meta_harness/desktop/tests/`

## 7. External Model MCP Bridge (`meiva_meta_harness/browser_http/external_mcp/`, `meiva_meta_harness/external_bridge/`)

Authenticated remote MCP endpoint allowing external model clients to invoke
supported host capabilities.

- **Capabilities & invariants**: Streamable HTTP MCP transport (`/mcp`)
  protected by OAuth 2.0 + PKCE (`/.well-known/oauth-*`, `/oauth/*`) with
  explicit token revocation (`/bridge/admin/revoke`) and scoped attachment reads.
- **Primary entries**: [external MCP README](../meiva_meta_harness/browser_http/external_mcp/README.md),
  [external bridge](../meiva_meta_harness/external_bridge/),
  [route contracts](../meiva_meta_harness/browser_http/contracts/routes.py)
- **Verification**:
  - `.venv/bin/pytest -q meiva_meta_harness/browser_http/external_mcp/tests/ meiva_meta_harness/external_bridge/tests/`
  - Route contract checks via `.venv/bin/python scripts/content_lint/check_doc_references.py`
