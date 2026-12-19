# Services

The agent-host deployer (`python -m scripts.host_ops.host_deploy`, implementation
in `services/agent_runner/host_deploy/`) stages each release under
`<host_home>/releases/<release_id>`, switches `current` and `previous`, derives
and installs every unit spec through the `ProcessSupervisor` port, copies the
release `*_entry.py` launchers into `<host_home>/bin`, and reloads the installed
launchd units. The unit-spec table in
`services/agent_runner/host_deploy/plist.py:UNIT_SPECS` covers the host, the web
unit and every sidecar; the host config names the unit labels and the installed
sidecar plists name which sidecars a host runs.

- **Agent Host** (`io.meiva.host.<node>`) —
  `services/agent_runner/agent_host/`: one daemon per machine runs local agents
  as asyncio turns, owns `state/host.db` and each agent's
  `state/agents/<uuid>/agent.db`, and serves the API and the `:8280` browser
  origin that proxies the loopback web unit on `:8290`. See
  [Host Agent registry in host.db](../agent_runner/agent_host/lifecycle/docs/host-registry.md)
  and the host runtime entry point (`services/agent_runner/agent_host/invocation/host_runtime/`).
- **Web** (`io.meiva.web.<node>`) — `ui/web`: the loopback Next.js server on
  `127.0.0.1:8290`, started by the release's `web_entry.py`. Its plist is
  rendered and installed by the deployer.
- **Managed sidecars** (`io.meiva.host.<node>.sidecar.<kind>`) — entry modules
  listed in `services/agent_runner/host_deploy/plist.py:SIDECAR_MODULES`; for
  every installed sidecar unit the deployer renders and installs its plist from
  the unit-spec table:
  - `browser` — `services.desktop.browser.daemon`: the shared headed Chrome
    and its in-unit `browser-mcp` child; the spec carries `--machine-name`
    (`computer-mcp` carries it too);
    [Browser service](agent_runner_side/browser/browser/browser.md).
  - `computer-mcp` — `services.desktop.computer.mcp_daemon`: desktop actions
    through the permissions helper;
    [Computer-mcp](agent_runner_side/computer-mcp/computer-mcp.md).
  - `embeddinggemma` — `services.derived.embeddinggemma.daemon`: local text
    embeddings; the spec carries `--credentials-file` and `--require-api-key`;
    [EmbeddingGemma](gateway_side/memory_indexer/embeddinggemma.md).
  - `memory-indexer` — `services.derived.memory_indexer.daemon`: the memory-pool
    vector index; the spec carries `--credentials-file` and `--require-api-key`;
    [Memory-Indexer](gateway_side/memory_indexer/memory-indexer.md).
  - `memory-search` — `services.derived.memory_search.daemon`: the local NumPy
    vector store; [Memory Search](gateway_side/memory_search/memory-search.md).
  - `pty-sessions` — `services.agent_runner.pty_sessions.daemon`: persistent
    agent shells;
    [PTY sessions](../../base/sessions/pty/docs/pty_sessions/pty_sessions.md).
- **External bridge jobs** (`io.meiva.bridge.*`) — `services/external_bridge`:
  standalone senders launched through this host's `node_entry.py`; their plists
  are written by `services.external_bridge --install-launchd` without loading
  them. The deployer discovers their installed plists and verifies each
  restarted bridge's PID and release interpreter path. See
  [external bridge](../external_bridge/README.md).
- **Permissions helper** — `services/desktop/permissions_helper/`: the signed
  `MeivaPermissionsHelper.app` kept alive by its own launchd job installed and
  loaded by its lifecycle (`lifecycle.install_and_load`), outside release
  activation, the macOS TCC ancestor of the host tree. See
  [Permissions Helper](agent_runner_side/permissions-helper/permissions-helper.md).
- **External MCP gateway** — `services/agent_runner/external_mcp/`: the `/mcp`
  server and OAuth endpoints served by the host;
  [External MCP Gateway](../agent_runner/external_mcp/README.md).
- **Browser HTTP surface** — `services/agent_runner/browser_http/`: the
  browser-origin API and web-proxy routes served by the Agent Host.

See [Agent-runner side](agent_runner_side/agent_runner_side.md) and
[Gateway-side memory services](gateway_side/gateway_side.md) for the current
sub-indexes.
