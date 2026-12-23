# Host services

The process layout on a Host is the Agent Host plus its launchd-managed
web unit and sidecars. The deployer renders the host, web unit and every
configured sidecar from one unit-spec table
(`meiva_meta_harness/host_deploy/plist.py:UNIT_SPECS`) using the typed
`deploy` owner and the process-environment/lifecycle tables; `deploy.sidecars`
names which sidecars a host runs, and there is no service roster or
capability-gated manifest.

| Unit / sidecar kind | Responsibility | File |
|---|---|---|
| host (`meiva.host.<node>`) | local agents as asyncio turns, SQLite `host.db` and `agent.db` | `meiva_meta_harness/agent_host/` |
| web (`meiva.web.<node>`) | loopback Next.js server on `127.0.0.1:8290` | `ui/web/` |
| `browser` | shared headed Chrome and its in-unit `browser-mcp` child | [Browser](browser/browser/browser.md) |
| `computer-mcp` | desktop actions through the signed permissions helper | [Computer-mcp](computer-mcp/computer-mcp.md) |
| `pty-sessions` | persistent agent shells | `meiva_meta_harness/pty_sessions/` |
| permissions helper | macOS TCC ancestor, its own LaunchAgent | [Permissions Helper](permissions-helper/permissions-helper.md) |

`meiva_meta_harness/agent_host/` also hosts the shared capability service
behind the Unix-socket SDK and `/mcp`, and the browser-origin HTTP surface
(`meiva_meta_harness/browser_http/`). External bridge jobs
(`meiva.bridge.*`) are launched through the host's `node_entry.py`; see
[Background services](../services.md).
