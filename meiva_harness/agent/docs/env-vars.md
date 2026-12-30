# Environment Variables

## Launch environment and credentials

The [process table](../../../base/host/env/processes.py) selects OS keys, proxy settings
and validated launch facts for each process kind.

| Launch fact | Purpose |
|---|---|
| `HOME` | OS account home, including external CLI login state |
| `MEIVA_HOME` | Shared Meiva data such as workspaces, memory and desktop state |
| `MEIVA_NODE_HOME` | Host home with `host.json`, credentials and host state |
| `MEIVA_MACHINE_NAME` | Host identity supplied by the launcher |
| `MEIVA_AGENT_ID` | The Agent's UUID, for launches that require an explicit agent identity |

Scripts can use `$MEIVA_WORKSPACE` after changing directories. The launch exports the workspace
for convenience. Workspace resolution in Python through `meiva.self.WORKSPACE` uses the Meiva home
and Agent identity, so a shell assignment cannot redirect SDK file operations.

An Agent's identity is its UUID. Its alias (`meiva.self.ALIAS`) is an optional short number
for display that comes from the Host; it is never a key, a path part or an environment value.

Meiva-owned processes use the [host credentials reader](../../../base/host/env/credentials.py)
for the file named by `host.json` `credentials_file`. SDK consumers load it under
`MEIVA_NODE_HOME` when they first need a key. Desktop auto-login uses the unified
`<host_home>/meiva.token` file.

Claude Code, Codex and Antigravity use their own account login. The process table
closes each CLI launch and probe against ambient auth and config-dir overrides.

The PTY unit and its shells use the `SIDECAR` and `AGENT_SHELL` recipes. The
PTY socket accepts declared launch facts and OS fields. Homes and proxy settings
come from the service. One-shot shell commands use `TOOL`, and permissions
probes and native process session launchers use `HELPER_CHILD`. See
[Agent Sessions](sessions.md).
