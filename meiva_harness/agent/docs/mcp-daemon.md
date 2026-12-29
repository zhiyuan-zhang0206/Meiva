# MCP Daemon

## What it is
MCP (Model Context Protocol) server manager. A single per-machine daemon process (`python -m mmhr.entrypoints.mcp_server [socket_path]`) owns the lifecycle of all MCP server sessions on the host and serves every agent over one Unix socket (`$MEIVA_HOME/run/mcp_daemon.sock`). On macOS the Host installs and supervises it as the [`mcp-daemon` sidecar](../../../mmhr/docs/services/services.md); on Linux, where the deployer manages no units, start it yourself. On SIGTERM or SIGINT it ends every open connection and its children, then exits; it refuses to start over a live socket.

A per-agent daemon child would cost one process and its memory for every agent. Sharing the process shares no state: **session isolation is per client connection** — each agent's connection gets its own session cache, and when a connection closes its MCP server subprocesses are released.

## Core Responsibilities
- **One shared daemon per machine**: binds `mcp_daemon_shared_socket(home)` (`$MEIVA_HOME/run/mcp_daemon.sock`); no agent_id in the path
- **Per-connection session isolation**: sessions/stacks/locks are created inside `handle_connection`; agent A can never reach agent B's chrome/x sessions; connection close cleans up its MCP server children
- **Server subprocess sharing** (`"shared"` spec, `mmhr/entrypoints/mcp_server.py`): a `.mcp.json` entry may declare `"shared": "browser"` (dial the browser-mcp service's line protocol directly without a child process) or `"shared": true` (one daemon-wide stdio child serves every connection, serialized per server, for stateless servers like x). Only `"shared": true` sessions live in the daemon-wide buckets (the `DaemonWide.shared` buckets `run_daemon` builds once and hands to every connection's `Scope`), released at daemon shutdown, not on connection close; `"shared": "browser"` sessions are per-connection — each agent connection keeps its own socket, so the browser-mcp service's page affinity isolates agents and no connection can corrupt another's request-id stream
- **Remote (`url`) servers**: `connect_server` plans the transport from the entry (`mmhr/entrypoints/mcp_daemon/planning/plan.py:plan_connect`) and routes a `url` entry to `connect_http` — Streamable HTTP (`streamable_http_client`), no child process. Static auth rides in `headers`; `"oauth": true` builds the OAuth 2.1 client (`mmhr/entrypoints/mcp_daemon/oauth.py`, browser flow) and stretches the connect envelope to 600 s (`OAUTH_FLOW_TIMEOUT_S`); failures close the local stack and fail fast, same discipline as stdio
- **JSON-line protocol over Unix socket**: `{"id", "method": "list_tools"|"call_tool"|"ping", "params": {...}}` — `ping` returns `{"id", "ok": true, "result": "pong"}` without touching an MCP session; the startup guard (`mmhr/entrypoints/mcp_daemon/guards.py:socket_is_live`) dials the socket and sends `ping` to detect a live occupant and refuse starting over it — result payloads keep camelCase (`inputSchema` / `isError` / `structuredContent`): SDK v2 field names are snake_case, re-serialized `by_alias=True`, so this agent-facing contract never changed with the SDK upgrade
- **Transport-error retry**: discovery and connection selection may retry known transport failures with a finite budget before a tool starts (`mmhr/entrypoints/mcp_daemon/planning/policy.py:retry_delay`: three tries, the wait doubling from 1 s and capped at 8 s). Once a tool starts, a lost reply is UNKNOWN and is not replayed. The SDK requires this daemon and never falls back to a local server.
- **Daemon required**: an absent or stale shared socket fails the call; the SDK does not own local MCP subprocesses.

## Key Dependencies
- [SDK Surface — meiva.* Tool Overview (Index)](../../../meiva/docs/sdk-surface/sdk-surface.md) — `meiva.mcps` SDK connects to the shared socket
- [MCP OAuth 2.1 Flow](../../../docs/mcps/oauth.md) — OAuth 2.1 authorization-code + PKCE flow for remote servers

## Entry Points
- `mmhr/entrypoints/mcp_server.py:main()` — daemon entry; no args = shared socket, one arg = explicit path (tests)
- `mmhr/entrypoints/mcp_server.py:run_daemon(socket_path, config)` — bind + serve; per-connection `handle_connection`. `config` is the frozen `mmhr/entrypoints/mcp_daemon/planning/policy.py:DaemonConfig` that `main` reads from the process once (connect timeout, display availability, home, retry policy)
- `base/host/net/mcp/desktop/browser.py:connect_browser_direct(home, cdp_port)` — in-daemon line-protocol client for the browser-mcp service (the `"shared": "browser"` path; no subprocess)
- `mmhr/entrypoints/mcp_server.py:connect_http` — remote Streamable HTTP / OAuth connect (no child process)

## Notes
- Session cache lives per connection for non-shared servers: two agents listing the same server each spawn their own MCP server child (isolation for stateful servers). `"shared"` servers opt into one child for everyone: `"browser"` (chrome — process-less direct dial to the browser-mcp service, keeping per-connection page affinity) or `true` (x — one daemon-wide stdio child, serialized; safe because that server keeps no per-connection state)
- A shared stdio child stays resident after its last connection closes (released at daemon shutdown) — the memory win is N×child → 1×child, not child → 0
- `mcp_daemon_shared_socket(home)` lives in `base/paths/__init__.py` — the single source of truth for the naming convention
- Old per-agent socket files (`mcp_daemon.<id>.sock`) are obsolete; a leftover stale file is harmless (nothing binds it)
