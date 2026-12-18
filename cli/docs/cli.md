# CLI

`cli.parsers` owns settings-free syntax. `parse_args` takes the argv the entry
names (it never reads `sys.argv`) and preserves argparse defaults, help and error
exits without dispatch; `build_parser` composes handler
bindings; `command_options` gives doc checks command-scoped long options and
aliases. Parsing preserves caller-owned children. Agents/questions
and impersonation builders live in `cli.commands.agents`, extensions in
`cli.commands.extensions.parsers`, others in `cli/parsers/`. Adapters lazy-import
`cmd_*` at dispatch; `pyproject.toml` installs `.venv/bin/meiva` via `uv sync`.
Operator inputs are described in [Operator database composition](../database/README.md).

## Top-Level Commands

### Host Commands
| Command | Function |
|---------|----------|
| `meiva firewall status` / `meiva firewall sync` | macOS Application Firewall allowlist manifest: `status` renders each manifest purpose, glob, resolved path, and Allow/Block/Missing state; `sync` applies it (repair + prune stale rules), falling back to non-interactive `sudo -n` and reporting manual commands when elevation is required |

The legacy PostgreSQL/Redis cluster lifecycle CLI (its init, start, stop,
restart, status and converge verbs and the cluster verb group) was retired.
Hosts are deployed, updated and rolled back by the fleet cutover
(`python -m scripts.host_ops.host_deploy.cutover_bootstrap --help`) and inspected with `python -m scripts.host_ops.host_deploy status`; see
[Updating a networked cluster](../../docs/conventions/runbook.md#updating-a-networked-cluster).

### Agent & Ops

Agent lifecycle, context reads, local operations, and package-management command
groups are enumerated in [CLI Operator Surfaces](operator-surfaces/operator-surfaces.md).

`meiva schedules` creates declarative `at`, `cron`, and `every` triggers from a
Python payload or wake message, exposes lifecycle controls and run/log reads, and
keeps provisioning/verification commands for compatibility daemon migration.

Package acquisition is separate and has no cluster effects:
[Locked Python Installation](python-install.md).

## Command Modules

The module split behind these verbs is enumerated in
[CLI Command Modules](../commands/docs/commands.md).

## Design Principles

- **Ops-layer only**: not exposed to agents (they use the `meiva.*` SDK).
- **Settings-free parsing**: building the parser never loads Settings; handlers lazy-import their `cmd_*` at dispatch. `meiva pty` is settings-lite and data-plane-independent.

## Entry Points

See [fresh executable and embedded entry points](entry.md).

## Notes

- Bare `meiva` = `~/.local/bin/meiva`, a plain link to the production checkout's `.venv/bin/meiva`; it acts on `MEIVA_HOME`, else `~/.meiva`, like every CLI. A checkout's own `.venv/bin/meiva` runs that checkout's code, including directly in worktrees.
- Children: [CLI Command Modules](../commands/docs/commands.md) (the module split) · [Extension Commands (skill / mcp / memory)](../commands/extensions/docs/extensions.md) (the skill / mcp / memory surface).
