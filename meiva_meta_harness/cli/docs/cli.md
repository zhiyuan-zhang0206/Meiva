# CLI

`meiva_meta_harness.cli.parsers` owns settings-free syntax. `parse_args` takes the argv the entry
names (it never reads `sys.argv`) and preserves argparse defaults, help and error
exits without dispatch; `build_parser` composes handler
bindings; `command_options` gives doc checks command-scoped long options and
aliases. Parsing preserves caller-owned children. Agents/questions builders live in `meiva_meta_harness.cli.commands.agents`, extensions in
`meiva_meta_harness.cli.commands.extensions.parsers`, others in `meiva_meta_harness/cli/parsers/`. Adapters lazy-import
`cmd_*` at dispatch; `pyproject.toml` installs `.venv/bin/meiva` via `uv sync`.
User inputs are described in [User database composition](../database/README.md).

## Top-Level Commands

### Host Commands
| Command | Function |
|---------|----------|
| `meiva root install` / `status` / `uninstall` | Install, inspect, or remove the resident `meiva-root` supervisor daemon (`LimitLoadToSessionType = Aqua` on macOS, `systemd --user` on Linux) |
| `meiva start` / `stop` / `update` | Control this host, or the `--hosts` / `--all` selection, strictly via `meiva-root` HTTP (`POST /root/v1/start`, `/stop`, `/stage`, `/activate`; zero SSH) |
| `meiva fleet status` | Health and releases of the local and peer `meiva-root` endpoints configured in `host.json` |
| `meiva firewall status` / `meiva firewall sync` | macOS Application Firewall allowlist manifest: `status` renders each manifest purpose, glob, resolved path, and Allow/Block/Missing state; `sync` applies it (repair + prune stale rules), falling back to non-interactive `sudo -n` and reporting manual commands when elevation is required |

Use `meiva root`, `meiva start/stop/update` (`--hosts` / `--all`), and `meiva fleet status` for zero-SSH
lifecycle control over `meiva-root` (see
[Updating a networked cluster](../../../docs/conventions/runbook.md#updating-a-networked-cluster)).

### Agent & Ops

Agent lifecycle, context reads, local operations, and package-management command
groups are enumerated in [CLI User Surfaces](user-surfaces/user-surfaces.md).

`meiva schedules` is a thin client of the host API's `/api/schedules` surface
(`ls`, `get`, `start`, `stop`, `run-now`, `delete`, `runs`, `logs`), connected the
same way as `meiva agents`.

Package acquisition is separate and has no cluster effects:
[Locked Python Installation](python-install.md).

## Command Modules

The module split behind these verbs is enumerated in
[CLI Command Modules](../commands/docs/commands.md).

## Design Principles

- **Ops-layer only**: not exposed to agents (they use the `meiva.*` SDK).
- **Settings-free parsing**: building the parser never loads Settings; handlers lazy-import their `cmd_*` at dispatch. Local commands such as `meiva logs rotate` are data-plane-independent.

## Entry Points

See [fresh executable and embedded entry points](entry.md).

## Notes

- Bare `meiva` = `~/.local/bin/meiva`, a plain link to the production checkout's `.venv/bin/meiva`; it acts on `MEIVA_HOME`, else `~/.meiva`, like every CLI. A checkout's own `.venv/bin/meiva` runs that checkout's code, including directly in worktrees.
- `meiva agents` and `meiva schedules` use `--node-config`, `MEIVA_NODE_CLIENT_CONFIG`, or the local host discovered from `MEIVA_NODE_HOME`'s `host.json` and token file; see [User surfaces](user-surfaces/user-surfaces.md).
- Children: [CLI Command Modules](../commands/docs/commands.md) (the module split) · [Extension Commands (skill / mcp / memory)](../commands/extensions/docs/extensions.md) (the skill / mcp / memory surface).
