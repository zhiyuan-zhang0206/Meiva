# Built-in wiring

## What is it
How the repository's bundled packages reach an agent. Meiva has two extension mechanisms, both outside the kernel: **Skills** (markdown instruction packages loaded on demand) and **MCP servers** (external tool servers). The four built-in features (`meiva_builtins/features/`) are static kernel modules, not an extension mechanism. See [Extensions](../../docs/extensions/extensions.md).

## Core Responsibilities
- **Skill system**: markdown instruction packages loaded on demand — agents read the full SKILL.md at the path `meiva.help(meiva.skills.<path>)` shows
- **MCP integration**: calls external MCP tool servers via `meiva.mcps.<server>.<tool>()`; the server set is a two-layer merge of **built-in `<repo>/meiva_builtins/mcps/*` (chrome) + per-machine `mcpServers` JSON** (`base/host/net/mcp/config.py`) — the machine file is an override/enable-disable layer, not the sole source
- **Built-in features**: graph contributions are listed in one place, `meiva_harness/features/registry.py`; the SDK surface an exec child gets is `meiva_harness/features/code/surface.py` — [Built-in features](../features/README.md)

## Key Dependencies
- [Agent Graph (LangGraph Execution Graph)](../../meiva_harness/agent/graph/docs/graph.md) — the `before_turn` hook container node lives in the execution graph
- [Agent State](../../meiva_harness/agent/docs/state.md) — features extend AgentState by declaring state classes in `contribute()`
- [System Prompt — System Prompt](../../meiva_harness/agent/graph/docs/system-prompt/system-prompt.md) — both features and skills inject system prompt content
- [MCP Daemon](../../meiva_harness/agent/docs/mcp-daemon.md) — MCP daemon subprocess management

## Entry Points
- `meiva_harness/features/registry.py:builtin_registry()` — the static `ExtensionRegistry` of the four features
- `meiva/support/context/extensions/__init__.py:FeatureContributions` — hooks, state, sections and notes a feature declares ([Feature Contributions](../features/docs/contributions.md))
- `meiva_harness/agent/state.py:plugin_state_schema()` — state field validation
- `meiva/skills/__init__.py` — skill loading and help() rendering
- `meiva/mcps/__init__.py` — MCP client interface

## Notes
- MCP servers can be enabled/disabled per machine (`~/.meiva/mcp_enabled.json`); the four features have no enable switch
- Skills are pure markdown files, with no runtime state — the lightest extension method
