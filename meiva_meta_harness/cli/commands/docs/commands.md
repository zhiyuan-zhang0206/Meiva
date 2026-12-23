# CLI Command Modules

## What it is

`meiva_meta_harness/cli/commands/` holds the `meiva` command domains. `meiva_meta_harness.cli.parsers.build_parser`
composes settings-free domain builders. Agents/questions are owned by
`agents/parsers.py`; other builders remain in
`meiva_meta_harness/cli/parsers/`. Each builder binds its own `_h_*` adapter,
which lazy-imports the runtime `cmd_*` implementation at dispatch. There is
no registry or feature mechanism; the wiring is the parser.

`meiva_meta_harness/cli/commands/__init__.py` is an empty package door: no import work and no
re-exports, so `import meiva_meta_harness.cli.commands` loads nothing else, Settings included.
Each command module is its own door; parser adapters lazy-import
`cmd_*` from the module that defines it, and test seams patch there. The
subpackages hold the domains, each an independent package door:

- `agents/` — the `meiva agents` client commands and the computer-use daemons.
- `management/` — schedules
- `extensions/` — skills, MCP servers, memory
- `observability/` — local log rotation and retention (`logs.py`)
- `host_render/` — the rendered-file guard (`rendered_file.py`) and the host
  preparation context (`spec.py`).
- `firewall/` — the firewall wiring behind `meiva firewall status` /
  `meiva firewall sync` (`firewall.py`, `firewall_command.py`, `plans/firewall_report.py`).

## Notes

The cross-cutting notes live in [Command package notes](commands-notes.md).

## Key Dependencies

- [CLI](../../docs/cli.md) — the CLI domain overview: verbs, cluster identity, idempotent first start
- [Extension Commands (skill / mcp / memory)](../extensions/docs/extensions.md) — the `meiva skill` / `meiva mcp` / `meiva memory` surface
