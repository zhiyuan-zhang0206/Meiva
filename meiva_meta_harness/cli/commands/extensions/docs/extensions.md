# Extension Commands (skill / mcp / memory)

## What it is

The CLI surface over the two extension boundaries, skills and MCP servers. There is no install
registry: a user skill is a directory under `$MEIVA_HOME/skills/` and every top-level directory
loads (the built-in ones, which the Host copies there, and the user's own);
an MCP server is a definition merged from built-in files, built-in features' `.mcp.json` and the
machine config. `parsers/` owns settings-free builders and handlers; `meiva_meta_harness.cli.parsers` composes them.

## Verbs

```bash
meiva skill scan <name-or-path>                 # run the supply-chain scan (exit 2 on criticals)
meiva mcp add <name> --json '{"command": "npx", "args": ["-y", "server-x"]}'
meiva mcp add <name> --command <cmd> [--arg=A]... [--env K=V]...
meiva mcp list (ls) | remove <name> | enable <name> | disable <name>
meiva memory init                               # provision the memory-pool checkout and its template
```

`--arg` values starting with `-` need the `--arg=-y` form, or use `--json`.

`skill scan` is the only supply-chain check the CLI runs: there is no install verb. The skill
tree builder also refuses to mount a skill with a critical finding.

## MCP merge layers

A server reaches an agent through one of these layers, merged in this order, later shadowing
earlier:

1. **built-in** — ships in the repo (`<repo>/meiva_builtins/mcps/*`; today just `chrome`)
2. **machine** — `meiva mcp add` writes an entry straight into `$MEIVA_HOME/mcp.json`

A disabled server (`mcp_enabled.json`, per-host overlay) stays defined but is dropped from the
set the agent connects; `--include-disabled` callers still see it. MCP enable can also be toggled
cluster-wide from the Control page (`GET/PUT /api/inventory`). MCP is a cross-vendor standard, so
a `mcpServers` object pasted from any vendor's README works as-is.

## Two invariants worth knowing

- **Launch form**: built-in servers declare a *relative* interpreter (`.venv/bin/python`) and are
  spawned from the repo root (`meiva/mcps/config.py:server_cwd`). Never `uv run`: that leaves a
  resident wrapper process per agent per server, pure overhead at the target agent density.
  Machine entries keep cwd `None`; their command line is the third party's own.
- **Secrets**: a spawned server's environment is `get_default_environment()` (only `HOME` /
  `LOGNAME` / `PATH` / `SHELL` / `TERM` / `USER` on POSIX) merged with its `.mcp.json` `env`, so
  **that `env` dict is the only channel** by which a token reaches a server. A value in
  `$MEIVA_HOME/.env` does not propagate. For a machine entry use `meiva mcp add --env`.

## Key Dependencies

- [MCP integration](../../../../../docs/mcps/mcps.md) — the MCP domain node
- [Skill sources](../../../../../docs/skills/skill-sources.md) — built-in and user skills in `$MEIVA_HOME/skills/`, and which are whose
