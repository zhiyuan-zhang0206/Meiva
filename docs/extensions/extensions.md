# Extensions

## What It Is

Meiva has exactly two extension mechanisms, and both live outside the agent kernel:

- **MCP servers** give an agent new tools. They run as separate processes (stdio) or remote
  endpoints (Streamable HTTP), so a third-party tool never loads into the agent host.
  See [MCP Integrations](../mcps/mcps.md).
- **Skills** give an agent new instructions: markdown packages (`SKILL.md`) the agent reads on
  demand. See [Skill System](../skills/skills.md).

There is no third mechanism. The kernel has no dynamic Python plugin engine: no manifest, no
discovery scan, no enable switch, no registration API for hooks, SDK namespaces or system-prompt
sections. Behavior that must run inside the agent graph is a built-in feature (below), changed
through a repository PR like any other kernel code. The decision and its rationale (MCP already
covers the third-party boundary with process isolation) are recorded in
[five-station post-pg architecture, Station 3](../decisions/2026-12-17-five-station-post-pg-architecture.md).

## Choosing a Mechanism

| You want to... | Use |
|---|---|
| Let agents call an external API, CLI, database or service | An MCP server (`meiva mcp add`, or a built-in under `meiva_builtins/mcps/`) |
| Teach agents a procedure, a convention or a domain | A skill (`$MEIVA_HOME/skills/<name>/SKILL.md`, or a project-local `.agents/skills/`) |
| Change what the agent graph does every turn (prompt, hooks, state) | Not an extension: change kernel code, or one of the built-in features |

An MCP server and a skill compose: a skill documents how to use a server's tools well, and the
server supplies the tools.

## Built-in Features Are Not Extensions

Five capabilities ship as static modules of the kernel repository under
`meiva_builtins/features/`: `meiva_memory`, `meiva_code`, `meiva_fleet`, `meiva_self_evolution`
and `meiva_to_user`. They are wired by name in one list
(`meiva_builtins/features/registry.py`) and by one SDK surface
(`meiva_builtins/features/exec_surface.py`); nothing discovers, enables or disables them. What
they contribute to the graph is documented in
[Built-in features](../../meiva_builtins/features/README.md). Their ids are unchanged, so state
channels (`<id>__<field>`), config directories and telemetry names stay stable.

A feature may carry skills (its `skills/` directory is synced like any other built-in skill).
It does not carry MCP servers: a built-in MCP server lives under `meiva_builtins/mcps/`.

## Adding an Extension

1. **MCP server.** `meiva mcp add <name> ...` writes an entry into `$MEIVA_HOME/mcp.json`; any
   vendor's `mcpServers` object works as pasted. Layers, enable/disable and secrets are in
   [MCP Configuration Sources](../mcps/configuration.md).
2. **Skill.** Create a directory with a `SKILL.md` (frontmatter `name` and `description`, then the
   body) under `$MEIVA_HOME/skills/`; run `meiva skill scan <dir>` first for third-party content.
   Format and sources: [Skill System](../skills/skills.md),
   [Skill sources](../skills/load-directory-sync.md),
   [Project-local skills](../skills/project-local.md).
3. Use the `skill-creator` skill for catalog-quality descriptions and the `meiva-guide`
   `modification-layers` sub-skill to pick the layer.

## Related

- [MCP client access](../conventions/extensions/mcp-client-access.md) — the inbound direction: external MCP clients driving the cluster through the gateway `/mcp` endpoint.
- [Philosophy](../conventions/philosophy.md) — why the core stays small.
