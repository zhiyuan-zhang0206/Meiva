# Services

The agent-host deployer (run by `meiva-root` on `meiva update`, implementation
in `meiva_meta_harness/host_deploy/`) stages each release under
`<host_home>/releases/<release_id>`, switches `current` and `previous`, derives
and installs every unit spec through the `ProcessSupervisor` port, copies the
release `*_entry.py` launchers into `<host_home>/bin`, and reloads the installed
launchd units. The unit-spec table in
`meiva_meta_harness/host_deploy/plist.py:UNIT_SPECS` covers the host, the web
unit and every sidecar; the host config names the unit labels and which sidecars
the host runs.

- **Agent Host** (`meiva.host.<node>`) —
  `meiva_meta_harness/agent_host/`: one daemon per machine runs local agents
  as asyncio turns, owns `state/host.db` and each agent's
  `state/agents/<uuid>/agent.db`, and serves the API on `:8280`, to which the
  web unit on `:8290` forwards the page's `/api` requests. See
  [Host Agent registry in host.db](../../agent_host/lifecycle/docs/host-registry.md)
  and the host runtime entry point (`meiva_meta_harness/agent_host/invocation/host_runtime/`).
- **Web** (`meiva.web.<node>`) — `ui/web`: the loopback Next.js server on
  `127.0.0.1:8290`, started by the release's `web_entry.py`. Its plist is
  rendered and installed by the deployer.
- **Managed sidecars** (`meiva.host.<node>.sidecar.<kind>`) — entry modules
  listed in `meiva_meta_harness/host_deploy/plist.py:SIDECAR_MODULES`; for
  every sidecar configured in `deploy.sidecars` the deployer renders and installs
  its plist from the unit-spec table, and it removes the others:
  - `browser` — `meiva_meta_harness.desktop.browser.daemon`: the shared headed Chrome
    and its in-unit `browser-mcp` child; the spec carries `--machine-name`
    (`computer-mcp` carries it too);
    [Browser service](agent_runner_side/browser/browser/browser.md).
  - `computer-mcp` — `meiva_meta_harness.desktop.computer.mcp_daemon`: desktop actions
    through the permissions helper;
    [Computer-mcp](agent_runner_side/computer-mcp/computer-mcp.md).
  - `mcp-daemon` — `meiva_meta_harness.entrypoints.mcp_server`: connects every local
    agent to the MCP servers;
    [MCP Daemon](../../../meiva_harness/agent/docs/mcp-daemon.md).
  - `memory-indexer` — `meiva_meta_harness.derived.memory_indexer.daemon`: the memory-pool
    vector index (Gemini Embedding 2); the complete argv comes from
    `deploy.sidecars.memory-indexer`, with `--credentials-file` and conditional
    `--require-api-key` for `GEMINI_API_KEY`;
    [Memory-Indexer](gateway_side/memory_indexer/memory-indexer.md).
  - `memory-search` — `meiva_meta_harness.derived.memory_search.daemon`: the local NumPy
    vector store and single-hop `POST /v1/search_text` endpoint (Gemini Embedding 2);
    with `--credentials-file` and conditional `--require-api-key` for `GEMINI_API_KEY`;
    [Memory Search](gateway_side/memory_search/memory-search.md).
  - `pty-sessions` — `meiva_meta_harness.pty_sessions.daemon`: persistent
    agent shells;
    [PTY sessions](../../../meiva/support/sessions/pty/docs/pty_sessions/pty_sessions.md).
- **Bridge** (`meiva.bridge.local`) — [External Bridge](../../external_bridge/README.md).
  One process per machine serves every claimed Claude Code, Codex and
  Antigravity session. `meiva bridge install` installs and starts its
  LaunchAgent; `meiva update` retargets it to the new release.
  `meiva bridge chatgpt always` adds the login agent `meiva.chatgpt`, which only
  sets the variable that connects the ChatGPT app to the Bridge.
- **Permissions helper** — `meiva_meta_harness/desktop/permissions_helper/`: the signed
  `MeivaPermissionsHelper.app` kept alive by its own launchd job installed and
  loaded by its lifecycle (`lifecycle.install_and_load`), outside release
  activation, the macOS TCC ancestor of the host tree. See
  [Permissions Helper](agent_runner_side/permissions-helper/permissions-helper.md).
- **External MCP** — `meiva_meta_harness/browser_http/external_mcp/`: the `/mcp`
  server and OAuth endpoints served by the host;
  [External MCP](../../browser_http/external_mcp/README.md).
- **Browser HTTP surface** — `meiva_meta_harness/browser_http/`: the
  browser-origin API (including the authenticated `GET /api/notifications` snapshot poll read by
  the desktop bridge) and web-proxy routes served by the Agent Host. The host-local snapshot owner
  is described in
  [Host notification snapshots](../../agent_host/invocation/docs/notifications.md).

See [Host services](agent_runner_side/agent_runner_side.md) and
[memory services](gateway_side/gateway_side.md) for the current sub-indexes.
