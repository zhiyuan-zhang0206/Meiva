# MCP Server System

MCP servers expose external tools to Meiva agents at runtime. Each server
registers one or more tools that agents call through `meiva.mcps.<server>.<tool>()`.

## Available Servers
- [Chrome](../../../meiva_builtins/mcps/docs/chrome/chrome.md) — browser automation (navigate, click, fill forms, screenshots)

## How MCP Works
MCP servers run as child processes managed by the shared per-machine MCP
daemon (`meiva_meta_harness/entrypoints/mcp_server.py`). On macOS the Host runs it as its
`mcp-daemon` sidecar; on Linux, where no units are managed, start
`python -m meiva_meta_harness.entrypoints.mcp_server` yourself. Tool
discovery is **lazy, not at startup**: config reloads on every call
(`meiva/mcps/config.py:load_mcp_config`), and tool lists load on first access (daemon → 24h disk
cache for metadata only) — `meiva.help(meiva.mcps)` lists the servers from configuration and
`meiva.help(meiva.mcps.<server>)` prioritizes the cache, so neither triggers a connection; the daemon does not prefetch at boot.

Remote `url` entries spawn no child: the daemon dials the Streamable HTTP endpoint directly. The SDK never creates a local server.

**When a call fails**, the error says which side failed: `MCPConnectError: the MCP daemon is not running` means nothing listens on the daemon's socket, and `MCPCallError: MCP server '<name>' failed: …` means the daemon runs and that server could not start or answer.

**Server subprocess sharing**: a server's `.mcp.json` may declare `"shared"`
to avoid one stdio child per agent connection. `"shared": "browser"`
(chrome) makes the daemon dial the browser-mcp service directly — no child
at all, replacing the per-agent wrapper. `"shared": true` (x) keeps one daemon-wide child for every connection, serialized per server
(only safe for stateless servers; stateful servers stay per-connection).

**Stdio environments** use the `MCP_CHILD` recipe in
[`base/host/env/processes.py`](../../../base/host/env/processes.py).
It supplies account `HOME`, host and Meiva homes, proxy settings, and OS
process mechanics. A server's explicit `env` entries supply server-specific
settings. The process recipe takes precedence for keys it supplies, and
reserved credential and provider-login names in an entry fail at connect.
The process table records SDK ownership. The MCP SDK opens a separate POSIX
session for each stdio child and stops it when that connection's stack closes.
The daemon uses the shared shutdown signal helper and
its own socket identity check to reap a stale daemon before binding.

**Remote servers**: a `url` entry (validated by `meiva/mcps/config.py:server_url`) is an http(s) Streamable HTTP endpoint — mutually exclusive with `command` — with one auth mode: static `headers` (str → str, API-key style) or `"oauth": true`, a full OAuth 2.1 authorization-code + PKCE browser flow ([MCP OAuth 2.1 Flow](../../../docs/mcps/oauth.md)).


**Context ownership**: the SDK stores one daemon socket client on the bound `MeivaContext` (`meiva/mcps/clients.py:McpClients`). Closing the context closes that client. No portal, local MCP session or SDK-owned server subprocess is created.

`meiva.boot.process_clients` supplies `McpClients` with its request timeout through `ClientSet`'s factory configuration. `McpClients` is built on first use: that is when the timeout is read from the configuration, once, and no transport starts. A timeout changed afterwards reaches only clients built after it: closing the set clears its clients, and a later use rebuilds them and reads the setting again.

**Structure**: the facade/implementation split of the SDK side and the values-and-shells split of the daemon are in [MCP Facade and Daemon Structure](structure.md).

## See Also
- [Skill System](../../skills/README.md) — skills vs MCP servers

# meiva.mcps — MCP Tool Server

## What it is

`meiva.mcps` exposes tools from external MCP (Model Context Protocol) servers. Each MCP server appears as a sub-module `meiva.mcps.<server>`, with tools as functions on it.

## Core API

- `meiva.mcps.<server>.<tool>(...)` — call an MCP tool. Pass parameters as named arguments (positional not allowed).
- `meiva.mcps.<server>.raw(tool, **args) → dict` — get the raw structured return of a tool (default call returns text).
- `meiva.help(meiva.mcps)` — list every configured server, each with the one-line `description` its configuration declares (a server that declares none is listed by name alone); `meiva.help(meiva.mcps.<server>)` lists that server's tools. There is no `servers()` or `description()` function: `dir(meiva.mcps)` and `meiva.help` are the listing, and a configured `description` that is not a string fails the render.

## Where Servers Come From

The server set is determined by config (not enumerated in `meiva/` source code). `meiva/mcps/config.py:load_mcp_config` **two-layer merge** (later overwrites same name):
1. builtin `<repo>/meiva_builtins/mcps/*/.mcp.json` (builtin layer, symmetric with builtin skills);
2. machine-level `$MEIVA_HOME/mcp.json` (applied last, overwrites defaults of same name).
On top of this, per-host **disabled overlay** (`meiva/support/packages/mcp_enabled.py:read_enabled`) — servers marked disabled are excluded from the returned map by default.
An absent overlay uses the existing default-on policy. An unreadable or invalid
overlay raises a configuration error before server selection; it never becomes
an empty server list or enables servers by default. `meiva mcp list` reports the
error and exits unsuccessfully. Definitions-only inventory can still inspect
all declared servers, but must read the overlay separately to report enable state.
Each tool request checks that its server remains enabled before reusing a daemon session. Disabling a server rejects later requests without terminating
existing sessions or cancelling an already-started call. Warm help metadata can
still list prior tools; it does not authorize their execution.

Built-in servers spawn with the repo root as cwd; machine returns None (keeping daemon cwd).

Server entries may carry `requires` host-capability pre-checks. The shared
`meiva/mcps/config.py:validate_requirements` accepts missing, null or an empty map
as no requirements; otherwise only `display` with a boolean
value is valid. Invalid declarations fail before a host probe in connections,
inventory capability checks and CLI list/enable. The CLI checks only declaration
validity; disabling remains possible even for a broken declaration. An unmet
valid requirement returns an actionable capability error rather than an opaque
failure from the underlying tool. `chrome` declares `display` — it drives a
headed browser. Builtin
server currently includes only **chrome**; other servers are installed outside
core, or declared in machine-level `mcp.json`.

## Key Dependencies
- [MCP Daemon](../../../meiva_harness/agent/docs/mcp-daemon.md) — MCP subprocess manager (long-lived serial connection process)
- [MCP OAuth 2.1 Flow](../../../docs/mcps/oauth.md) — OAuth 2.1 authorization-code + PKCE flow for remote servers

## Notes
Tool arguments are named — must be passed by name. Errors are returned as `MCPCallError`.
After a tool call starts, a lost transport or daemon response returns `MCPCallError`
with an unknown result; the SDK does not replay the call on a new session or
fall back to local execution. Tool discovery may retry transport failures;
a tool call can retry only when session selection fails before it starts.
The shared retry classifier checks concrete AnyIO, operating-system and MCP SDK
exception types and this platform's transport errno constants. A matching class
name alone does not make an unknown error retryable; required dependency import
failures propagate and are not cached as an empty retry policy.
Repeating a tool with at-least-once delivery requires a protocol-level
idempotency key and server deduplication.

SDK v2 (pinned `>=2.0.0,<3`, 2026-07-28 protocol revision): SDK field names are snake_case (`input_schema` / `is_error` / `structured_content`); the daemon serializes content `by_alias=True`, so the camelCase wire contract agents parse is unchanged.

### Cross-machine desktop MCP calls

Every `chrome` and `computer_use` tool advertises an optional keyword-only
`host: str` parameter. Omitting `host` (or passing the local machine name)
runs locally; passing another Fleet Host forwards over the authenticated
`:18282` `/peer/desktop-mcp` route (via the local `desktop-peer.sock`), with
up to 20 MiB file transfer: `computer.snapshot` and `chrome.take_screenshot`
with `filePath` persist on both hosts (mapping `$HOME`/`~/` prefixes across
machines and keeping the same snapshot stamp), while `chrome.upload_file`
stages in a private `0700` temp directory on the target host and cleans up
immediately. Unknown or unreachable hosts fail loudly and never fall back to
the local machine.
