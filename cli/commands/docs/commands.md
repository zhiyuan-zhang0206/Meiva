# CLI Command Modules

## What it is

`cli/commands/` holds the `meiva` command domains. `cli.parsers.build_parser`
composes settings-free domain builders. Agents/questions are owned by
`agents/parsers.py` beside `control.py`, `questions.py` and `timeline.py`.
`agents/impersonation_parsers.py` owns external-session and relay arguments beside
`impersonation.py` and `impersonation_relay.py`; other builders remain in
`cli/parsers/`. Each builder binds its own `_h_*` adapter,
which lazy-imports the runtime `cmd_*` implementation at dispatch. There is
no registry or plugin mechanism; the wiring is the parser.

`cli/commands/__init__.py` is an empty package door: no import work and no
re-exports, so `import cli.commands` loads nothing else, Settings included.
Each command module is its own door; parser adapters lazy-import
`cmd_*` from the module that defines it, and test seams patch there. Six
subpackages hold the domains, each an independent package door:

- `agents/` — lifecycle control, questions, timelines, external-agent
  impersonation, the pty allocation freeze and the computer-use daemons. The gateway
  verbs (`control.py`, `questions.py`, `questions_audit.py`, `timeline.py`) take the
  `GatewayAccess` their parser handler built from the command's configuration; the
  commands that read the shell's environment take it as a value the handler read once
  (`ImpersonationEnv`) and `pty` and `computer` take the invocation's home. The impersonation
  relay is a shell (`impersonation_relay.py`, `impersonation_adapters.py`) around strict
  decisions in `agents/relay/`.
- `management/` — schedules
- `extensions/` — plugins, skills, packages, MCP servers, memory; owns
  `materialize.py`, `skills_sync.py` and `external_skills.py`
- `observability/` — native LGTM desired state, the OTel collector, trace
  shipping, logs; owns `lgtm_native.py` and `otel_collector.py`
- `converge/` — the step contract (`spec.py`), the rendered-file guard
  (`rendered_file.py`) and the firewall wiring behind `meiva firewall status` /
  `meiva firewall sync` (`firewall.py`, `firewall_command.py`, `plans/firewall_report.py`).
- `jobs/` — `meiva jobs heartbeats` (`heartbeats.py`).

The lifecycle, cluster and data-plane command packages of the legacy
PostgreSQL/Redis cluster lifecycle CLI were retired.

`cli.commands.probe` owns service evidence, health-port occupancy checks and
readiness reports, with an explicit `__all__` contract. It probes and prints; the wording of
a service row and of the unready summaries is `probe_report.py` (strict: values in, text
out). Its declaration predicate stays local; tiering and source drift stay with their
`base.deploy` owners.

## Notes

The cross-cutting notes live in [Command package notes](commands-notes.md).

## Key Dependencies

- [CLI](../../docs/cli.md) — the CLI domain overview: verbs, cluster identity, idempotent first start
- [Package Commands (plugins / skill / mcp / packages)](../extensions/packages/docs/packages.md) — the `meiva plugins` / `meiva skill` / `meiva mcp` package surface
