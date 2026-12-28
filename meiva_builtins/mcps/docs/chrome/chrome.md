# Chrome MCP — native Chrome + chrome-devtools-mcp upstream

## What It Is
`meiva.mcps.chrome` lets agents drive a logged-in shared headed Chrome (navigate / click / fill forms / screenshot / DOM / console). It is **not** a standalone MCP server, but rather wraps the upstream `chrome-devtools-mcp` (Chrome DevTools MCP, npm package) into a two-stage bridge of "one upstream, many agents reuse".

## One Shared Chrome

Every Agent of a fleet uses this one Chrome. It is what an Agent is told
(`base/api_contracts/host/shared_chrome.py`): take the `chrome` tools when a browser is needed,
a headless browser only for isolated, signed-out or test pages, and never open another browser
window or connect to a debugging port.

The daemon enforces what it can for every caller (`desktop/browser/shared_chrome.py`): `resize_page`,
`isolatedContext`, `background` and `bringToFront` are absent from the catalog and a call that names
one fails with what to do instead (`emulate` changes a viewport without resizing the window). An
Agent's new page always opens in the background. A `new_page` without an Agent identity is a link the
user clicked in the desktop app, and comes to the front.

The external CLI harnesses mount the tools directly, from one list
(`agent_host/invocation/provider/desktop_mcps.py`): Claude Code and Antigravity get `chrome` and
`computer_use`. Claude Code reserves the name `computer-use` and leaves out a server that has it.
Codex mounts them as `meiva_chrome` and `meiva_computer` to avoid collisions with servers named
`chrome` or `computer_use` in the user's Codex config. It is instructed to avoid its built-in
browser and computer use. Claude Code starts with `--no-chrome`, which turns
off Claude in Chrome on the user's daily browser. Each mounted bridge carries its Agent ID.

Use Chrome for web pages. When desktop apps require GUI automation, use Meiva's computer tools
so that MeivaPermissionsHelper handles macOS permissions, Agents share control leases and the
user sees the control overlay. Prefer `ax_tree` and `ax_act` to pixel clicks and call
`release_control` when done. A [local bridged session](../../../../meiva_meta_harness/browser_http/external_mcp/README.md#desktop-apps)
receives `chrome_*` and `computer_*` through `/mcp/local`.

The node's `host.json` `deploy.sidecars` decides what is mounted (`browser` for `chrome`,
`computer-mcp` for `computer_use`), and the opening text follows the same decision. Whether the
service is up at that moment does not matter. On a Host with restricted permissions
(`harness_skip_permissions` false) managed Agents do not have these tools: no harness CLI would get a
call approved. A CLI lists the tools early, and the bridge waits for
the service while it does:

- Claude Code holds its first model request until the list arrives, at most 30 seconds. A service
  that takes longer leaves that session without `chrome`.
- Codex does not wait. Tools that arrive within about a minute appear in a later turn.

## Two and a Half Layers
```
agent's shared MCP daemon (meiva_meta_harness.entrypoints.mcp_server)
      ←Unix socket→ mcp_daemon (in-unit child of the browser launchd unit; socket/service named browser-mcp)
      ←→ chrome-devtools-mcp upstream ←CDP→ shared headed Chrome
```

- **chrome-devtools-mcp upstream** (Chrome DevTools MCP): the npm package that actually speaks CDP to drive Chrome. Its collector subscribes to targets across the **entire browser**, so each upstream buffers network/console traffic for all tabs.
- **mcp_daemon** (`meiva_meta_harness.desktop.browser.mcp_daemon`): the in-unit child of the `browser` launchd unit (the socket and service are still named `browser-mcp`). A per-machine **single** upstream, shared across all agents via a Unix socket. With one upstream per agent, every upstream buffers all browser traffic and memory grows with the number of browser agents; sharing one means each tab's traffic is received only once.
- **in-daemon line client** (`meiva/mcps/browser.py:connect_browser_direct`, wired via `"shared": "browser"` in `mcps/chrome/.mcp.json`): the agent's shared MCP daemon dials the browser-mcp service's line protocol directly, **no child process at all**. This avoids the memory cost of a `meiva_meta_harness.desktop.browser.mcp_wrapper` stdio bridge process per agent. Each agent connection keeps its own socket, so the daemon's per-connection page affinity still isolates agents; `renew_page` is a daemon-owned tool appended after the upstream catalog (see "Page Lifetime (TTL)"). The client self-heals a desynced stream (a response id that does not match the request, or a corrupt line): it rebuilds the socket and restarts the id counter, so a lost response line fails one call but never bricks the connection.

## Two Invariants (daemon side, to make a single upstream safe for multiple clients)
- **Serial lock**: machine-wide one-at-a-time browser operations, multi-step sequences do not interleave.
- **Per-connection page affinity**: chrome-devtools-mcp has only one global "current page", but each client has its own tab; the daemon re-selects the connection's page before forwarding page-scoped calls, so A's `click` won't land on B's tab; connections without a page are not forwarded to the global selected page (could be someone else's tab), instead they cold-start (navigate → new_page) or return a no-page error.

## Page Lifetime (TTL)
Every page this stack **creates** — an explicit `new_page`, or the auto-created page on a page-less first navigate — carries a hard TTL deadline (`page_lifecycle.DEFAULT_PAGE_TTL_SECONDS`, 24h), kept in `<home>/run/browser-pages.json` (one record per CDP target id, wall-clock epoch seconds) and enforced by the expiry sweep (`meiva_meta_harness/desktop/browser/page_lifecycle.py:reap_expired_pages`). Activity never extends it; a page in use across days is bounded by its TTL (reclaimed within a sweep interval). A terminated agent, or a dev server that dies under a live agent, leaves its tab in the shared Chrome until that deadline (24h by default).

- **Renewal** — `renew_page`, the daemon-owned tool: moves the caller's deadline to `now + ttl` (default: the configured TTL; max 24h per call), mirroring the shell `renew()` ruling. A passed deadline is not renewable — the sweep owns the page.
- **Scoping** — cleanup acts on pages with a TTL record, written when the stack creates a page (whether or not it got its group). The `Meiva #<uuid>` tab group only checks that the user has not taken the page: a page that was in its owner's group and is no longer is left open (its record is dropped), and a page in an agent group with no record is never recorded or closed (a Chrome restart leaves its restored tabs unrecorded and the user closes them, see the browser tab-groups doc); an ungrouped page that appears in some other tab group is the user's and is left open. Before every close the page is re-checked, an unreadable Chrome closes nothing, and the browser's last page is never closed. Selecting a user tab grants affinity only: the sweep never closes it, and `renew_page` refuses. Explicit `close_page` is unchanged.
- **Connection scope** — page ids are per upstream process (`chrome-devtools-mcp` renumbers from 1 on every restart), so affinity is not carried across a daemon restart and the agent rebuilds through the cold-start paths (or `list_pages` + `select_page`). The TTL records are carried: expiry and `renew_page` keep working for pages created before the restart (`renew_page` matches the selected page to the agent's own recorded pages by URL and refuses an ambiguous match). Pages are closed by CDP target id, not through `close_page`, on the first sweep after their deadline.
- **Expiry surface** — no invented "page expired" error: the next page-scoped call takes the existing no-page path; a fresh navigate cold-starts a new page with its own TTL.
- **Cleanup** — a `close_page` or expiry-sweep close drops the page's TTL record with it. A close counts only when the target is gone; otherwise the record stays (original deadline) and the next pass retries.

## Configuration Layer and Startup Form
chrome is the **builtin (native) layer** in the MCP config merge (builtin < machine, see [MCP Server System](../../../../meiva/mcps/docs/mcps.md)): its definition ships with the code in `mcps/chrome/.mcp.json`.

Launch is **relative path direct launch** for the declared command, never `uv run` (the latter is a persistent wrapper process, pure overhead under per-agent spawn): command writes a relative interpreter `.venv/bin/python`, and `meiva/mcps/config.py:server_cwd()` determines the spawn cwd per effective layer — built-in **pins to repo root**, so relative paths resolve to the repo venv. Since `"shared": "browser"` the daemon never spawns this command at all — it dials the browser-mcp service socket directly; the command line is retained for compatibility and as documentation of the underlying bridge.

## Gating / Lifecycle
- The local browser service is gated by its installed launchd unit, the display, and Chrome and npx availability — see [Browser service](../../../../meiva_meta_harness/docs/services/agent_runner_side/browser/browser/browser.md).
- The browser-mcp daemon establishes one upstream per process. Upstream death logs an error and exits after cleanup; there is no internal reconnect loop. Its exit makes the browser unit exit non-zero, so launchd/root restarts the browser unit (adopting Chrome). Reattachment can lose page affinity; continuity is not guaranteed.

## Key Dependencies
- [MCP Server System](../../../../meiva/mcps/docs/mcps.md) — overall MCP call mechanism (`meiva.mcps.<server>.<tool>`)
- [Browser — Headed Chrome Reuse Service](../../../../meiva_meta_harness/docs/services/agent_runner_side/browser/browser/browser.md) — service/lifecycle for shared Chrome startup + upstream daemon

## Entry Points
- `mcps/chrome/.mcp.json` — chrome MCP server definition (`"shared": "browser"` — daemon dials the browser-mcp service directly; declared command = relative direct launch `.venv/bin/python -m meiva_meta_harness.desktop.browser.mcp_wrapper`, also the stdio bridge the host turn provider launches)
- `meiva/mcps/browser.py` — in-daemon line-protocol client (the live chrome path)
- `meiva_meta_harness/desktop/browser/mcp_wrapper.py` — the per-agent stdio bridge (the declared command, launched by the host turn provider; current MCP daemons dial the service directly)
- `meiva_meta_harness/desktop/browser/mcp_daemon.py` — per-machine shared upstream daemon, the in-unit child of the `browser` launchd unit (socket/service named `browser-mcp`)

## Notes
- Unlike machine-configured MCPs, chrome is the **native/built-in** layer, implemented in the browser service and depending on a shared headed Chrome across agents — hence it spans the two subtrees mcps and meiva_meta_harness/desktop/browser.
