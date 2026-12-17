# MCP Installation & Startup Form

## Startup Form: relative paths, never uv run
For own server layers, `.mcp.json` uses a **relative** interpreter path `.venv/bin/python`. Spawn cwd comes from `meiva/mcps/config.py:server_cwd(name)` by **effective layer**: built-in → **repo root** (repo venv, `-m <pkg>` finds the top-level package); plugin/machine → None (third-party command line, not reinterpreted).
**Why not `uv run`**: it is a persistent wrapper process; at the 100-300 agent density target every agent×server would hang a wrapper — pure overhead. Pinning cwd for built-in also removes the old dependency on the agent's incidental cwd.

## Installation Mechanism (native vs machine)
- **native**: `<repo>/meiva_builtins/mcps/*/.mcp.json`, directory-scan discovered, unregistered.
- **machine**: `meiva mcp add` writes an entry into `$MEIVA_HOME/mcp.json`; the command line is third-party and is not reinterpreted. The out-of-core installed-package layer (`$MEIVA_HOME/mcps/<name>/`) was retired.
Parent: [MCP integration](mcps.md).
