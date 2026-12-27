# Meiva — project guidance for coding agents

Read [docs/contributing.md](docs/contributing.md) before repository work. It is
the contributor entry point for setup, scoped validation, self-review and PRs.
Follow the user's authorized scope.

## User authority

Explicit user instructions take precedence over every generic rule below and
in linked docs. User-authorized maintenance, hotfixes and direct database or
config migrations (for example a one-off SQLite edit on a host's `state/host.db`
or `state/agents/<uuid>/agent.db`, or a `~/.meiva/host/host.json` change) override
standing prohibitions and need no PR or CI roundtrip unless the user asks for
permanent repository code. Do not bake transitional shims into the repository.

## Project invariants

- Keep the core small. Meiva uses one `execute_code(code: str)` tool and the
  `meiva.*` namespace; see [philosophy](docs/conventions/philosophy.md).
- Fail fast on invalid model input and unknown enum values. Validate raw inputs
  at their boundary; do not silently replace required data with defaults.
- Fail fast only at real input boundaries. Add no guard, check or test for a
  state nothing in the system produces, such as an env var Meiva never sets or
  a path nobody configures.
- Prefer established dependencies over parallel implementations. Supported
  runtime is Python 3.12 with SQLite storage and the `host_runtime`
  (`~/.meiva/host/host.json`, `state/host.db`, `state/agents/<uuid>/agent.db`);
  runtime upgrades require an explicit project decision. No beta/nightly dependencies.
- Source, comments, documentation, prompts, errors and UI copy are English;
  there are no locale trees.
- Keep one source of truth for shared facts and
  [vocabulary](docs/conventions/architecture/vocabulary.md). Respect the enforced import
  contracts and generate derived schema/types/constants from their sources.
- A public SDK entry must guard an invariant or make a frequent operation
  shorter or harder to misuse; pure aliases are removed. See
  [when a public SDK entry earns its place](docs/conventions/python-conventions.md#when-a-public-sdk-entry-earns-its-place).
- Trace consumers before changing a contract; do not widen local checks into
  unrelated suites.
- Development is separate from a running deployment. Use an isolated checkout,
  its own real virtualenv and a temporary `MEIVA_HOME` for development tools that
  import application code. Pytest supplies its own isolation. A preview of a
  frontend or host change runs with its own home and host; it never uses a
  production home or database unless the user authorizes it.
  Inspecting or messaging agents on a running host uses that host's `meiva` CLI
  (`meiva agents ls`, `meiva agents timeline <id>`; `meiva agents send <id> <text>`
  carries user chat only; see [meiva-guide](.agents/skills/meiva-guide/SKILL.md)),
  never `.venv/bin/meiva` against the production home.
- One owner per fact: the host is the only reader and writer of its databases,
  an external CLI owns its own truth, and `host.json` is a closed static bootstrap
  ([philosophy](docs/conventions/philosophy.md)). A data migration preserves
  current behavior ([defensive patterns](docs/conventions/defensive-patterns.md#a-migration-preserves-current-behavior)).
- Every Meiva host is production. On a host that also serves production run only
  targeted checks and kill only your own PIDs
  ([load limit](docs/contributing.md#a-host-that-also-serves-production)); decide
  from these principles and ask the user only for value, money or authority choices
  ([team rules](docs/contributing.md#work-as-a-team-of-agents)).
- The repo carries the target database schema and, where a version has shipped,
  the step from it. A starting Host migrates its databases version by version.
  A schema change raises the owner's version and adds that step; keep other
  compatibility readers and shims out of the runtime.
  See the [schema transition guide](docs/conventions/data/schema-transitions.md).

## Code and documentation boundaries

- [Design Principles v2](docs/conventions/architecture/design-principles.md) defines
  the binding architecture rules for designs and design reviews.
- [Code placement, purity and dependency flow](docs/conventions/architecture/code-placement-and-purity.md)
  explains where new or refactored code belongs (`"strict"` pure core vs. effect
  shell vs. `[roots]` composition root), where ports and fakes live, and how to
  split modules without creating `meizel` debt.
- [Python conventions](docs/conventions/python-conventions.md) own coding and
  structure rules: import direction, file/directory and function budgets, and
  [dependency injection without test patching](docs/conventions/python-conventions.md#tests-do-not-patch-production-takes-what-a-test-needs-to-control)
  ([data in, decisions out](docs/conventions/python-conventions.md#data-in-decisions-out-the-forms-in-order)).
- [Import layering](docs/conventions/import-layering.md) explains the layering the
  `meizel.toml` manifests state; [technology selection](docs/conventions/technology-selection.md)
  explains dependency choices.
- Package `README.md` files and component-local `docs/` (plus the
  [architecture index](docs/README.md)) describe the current system and
  package boundaries in standard Markdown; `check_doc_references.py` checks links
  and CLI flags. Update the relevant docs in the same PR as the code.
- [Documentation maintenance](docs/conventions/doc-maintenance.md) owns placement:
  current cross-cutting rules in `docs/conventions/`, choices in
  `docs/decisions/`, incident analyses in `docs/postmortems/`, and plans in `future/`.
  Historical records are evidence, not current contributor instructions.
- [Defensive patterns](docs/conventions/defensive-patterns.md) explain recurring
  failure classes; read the relevant patterns before lifecycle or infra changes.

## Find the right reference

| Task | Reference |
|---|---|
| Locate product features, invariants, entries, and verification commands | [Feature map](docs/feature-map.md) |
| Set up development | [Development setup](docs/conventions/dev-setup.md) |
| Refresh a checkout's venv after a lock change | [Development setup](docs/conventions/dev-setup.md#refreshing-a-venv-after-a-lock-change) |
| Design or review an architectural change | [Design Principles v2](docs/conventions/architecture/design-principles.md) |
| Decide where code, types, ports or fakes belong | [Code placement, purity and dependency flow](docs/conventions/architecture/code-placement-and-purity.md) |
| Inject dependencies or remove test monkeypatches | [Data in, decisions out](docs/conventions/python-conventions.md#data-in-decisions-out-the-forms-in-order) |
| Run relevant tests | [Testing](docs/conventions/testing.md) |
| Review this contribution | [review-contribution](.agents/skills/review-contribution/SKILL.md) |
| Change the database | [Schema transitions](docs/conventions/data/schema-transitions.md) |
| Maintain SDK docstrings | [SDK docstrings](docs/conventions/sdk-docstring-discipline.md) |
| Understand runtime operations | [Runbook](docs/conventions/runbook.md) |
| Look up Meiva's shared Memory (read-only; write only with user approval) | [meiva-guide memory](.agents/skills/meiva-guide/memory/SKILL.md) |

Before moving or changing a symbol, use
`.venv/bin/python scripts/audit/where_used.py TARGET` (`pkg.mod:name`, a module
or a path). After a module move, use `scripts/audit/module_moves.py OLD=NEW`.
Repository skills live in `.agents/skills/`; built-in mirrors point into
`meiva_builtins/skills/`. Load an applicable skill when its capability is needed,
not merely because a process name appears in a document.
