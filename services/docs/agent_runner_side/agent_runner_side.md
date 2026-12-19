# Agent-runner services

The process layout on an agent host is the Agent Host plus its launchd-managed
web unit and sidecars. The deployer renders the web unit and every installed
managed sidecar from one unit-spec table
(`services/agent_runner/host_deploy/plist.py:UNIT_SPECS`); the installed
sidecar plists name which sidecars a host runs, and there is no service roster
or capability-gated manifest.

| Unit / sidecar kind | Responsibility | File |
|---|---|---|
| host (`io.meiva.host.<node>`) | local agents as asyncio turns, SQLite `host.db` and `agent.db` | `services/agent_runner/agent_host/` |
| web (`io.meiva.web.<node>`) | loopback Next.js server on `127.0.0.1:8290` | `ui/web/` |
| `browser` | shared headed Chrome and its in-unit `browser-mcp` child | [Browser](browser/browser/browser.md) |
| `computer-mcp` | desktop actions through the signed permissions helper | [Computer-mcp](computer-mcp/computer-mcp.md) |
| `pty-sessions` | persistent agent shells | `services/agent_runner/pty_sessions/` |
| permissions helper | macOS TCC ancestor, its own LaunchAgent | [Permissions Helper](permissions-helper/permissions-helper.md) |

`services/agent_runner/agent_host/` also hosts the shared capability service
behind the Unix-socket SDK and `/mcp`, and the browser-origin HTTP surface
(`services/agent_runner/browser_http/`). External bridge jobs
(`io.meiva.bridge.*`) are launched through the host's `node_entry.py`; see
[Background services](../services.md).
