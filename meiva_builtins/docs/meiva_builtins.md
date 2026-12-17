# Built-ins

`meiva_builtins/` contains packages shipped with the repository. These are
concrete implementations and instruction packages, separate from the generic
extension mechanisms (MCP servers and skills).

- `meiva_builtins/commands/` — bundled Composer prompt templates (`compact`, `recap`),
  discovered by `base/packages/composer_commands.py` in source and wheel installs.
  User templates in `$MEIVA_HOME/commands/` may override them. Planning and scope
  alignment use the existing `meiva-workflow` skill; no built-in `plan` template remains.
- [Built-in features](../features/README.md) — the five static kernel features (memory, code, fleet, self-evolution, to-user).
- [Skills catalog](../skills/README.md) — bundled instruction catalog.
- [Built-in MCP integrations](../mcps/docs/mcps.md) — bundled MCP integrations.

Shared package wiring is described by [Built-in wiring](extensions.md).
Mechanism contracts live in [Extensions](../../docs/extensions/extensions.md),
[Skill System](../../docs/skills/skills.md) and [MCP Integrations](../../docs/mcps/mcps.md).
