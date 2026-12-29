# MCP Configuration Sources

## The layers (merged, later overrides earlier)
1. **Builtin**: `<repo>/meiva_builtins/mcps/<name>/.mcp.json` — shipped with code (currently only `meiva_builtins/mcps/chrome/.mcp.json`)
2. **Machine**: user-custom `$MEIVA_HOME/mcp.json` — highest priority

Enable control: `~/.meiva/mcp_enabled.json` — `meiva mcp enable/disable` per-machine toggle across both layers.

## `requires` preconditions
`.mcp.json` entries may declare an optional `requires` precondition map.
Missing, `null` or an empty object means no requirements. Otherwise the only
key is `display`, and its value must be a JSON boolean.
Unknown keys, non-object maps and non-boolean values raise `MCPError` through
the shared `base/host/net/mcp/config.py:validate_requirements` boundary before host probes.

The MCP daemon refuses to connect a server whose requirement the host cannot meet
(`mmhr/entrypoints/mcp_daemon/planning/plan.py:unmet_requirement`); invalid declarations fail as operation errors.
Enabling an invalid declaration cannot write either inventory overlay.
`meiva mcp list` validates all declarations before printing inventory, and
`meiva mcp enable` validates the named declaration before writing its overlay.
These CLI checks do not probe host capabilities, and an override for a not-yet
defined server remains supported. Disabling a server does not validate its
requirements, so a broken declaration can still be explicitly turned off.

## Remote servers
An entry may declare `url` instead of `command` — a Streamable HTTP endpoint dialed directly (no child process). Two auth modes, mutually exclusive (fail-fast, `base/host/net/mcp/config.py:server_url`):
- `headers` — static auth (`{"Authorization": "Bearer …"}` / `{"x-api-key": …}`) for API-key servers (Firecrawl / Exa)
- `"oauth": true` — full OAuth 2.1 authorization-code + PKCE flow (`mmhr/entrypoints/mcp_daemon/oauth.py`): on 401 the provider discovers the authorization server (RFC 8414/9728), dynamically registers this client (RFC 7591), opens the user's browser at the authorization URL, receives the code on a loopback callback (`127.0.0.1:8931`), exchanges it for tokens and stores them at `$MEIVA_HOME/mcp_oauth/<server>.json` (0600); refresh tokens renew transparently and are reused across daemon restarts — authorization happens once per server, serialized per server so concurrent connections share one flow

The 2026-07-28 protocol revision is stateless over HTTP, so one endpoint serves every agent connection; `url` and `command` are mutually exclusive (fail-fast).
