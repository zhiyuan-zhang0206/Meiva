# System Prompt — System Prompt

## What it is

The Meiva harness system prompt carried in every Meiva Harness LLM call, built **once per context window** — `init_context` renders it when it lays the standing head down (an agent's first wake, and the turn after each compaction), never per turn. Constructed by `build_system_prompt()` in registration order: base guidance → SDK overview → behavior conventions → capability index.

External harnesses use their own provider CLI system prompts. `init_context` does
not build the Meiva Harness `execute_code` prompt, its feature sections, capability index
or standing notes for them; instead, it lays down `SystemMessage(handoff.render())`
at `messages[0]` (`harness_cursor = 0`) so the handoff document sent to the
external harness is recorded at `0.0` in the conversation timeline.

## Core Mechanism

### build_system_prompt (`meiva/input_composer/prompt/system_prompt.py:build_system_prompt`)
- The base is the `_BASE_SYSTEM_PROMPT` constant in `meiva/input_composer/prompt/_base_prompt.py` (the `{_MEIVA_OVERVIEW}` placeholder injects the SDK overview; `{_SEQUENTIAL_TOOL_CALLS}` takes the sequential tool-call sentence when `MEIVA_SYSTEM_PROMPT_SEQUENTIAL_TOOL_CALLS` is on, default off)—**it never reads `AGENTS.md` at runtime**
- Appends SDK documentation (the output of `meiva.help(meiva)`)
- Assembles `FRAMEWORK_SECTIONS`, `# Workspace`, and the registry's feature sections stably sorted by rank: core behavior (with `meiva_memory.memory_discipline_section` right after `# Keep It Simple`) → remaining framework & feature behavior sections → `# Capabilities` at the tail (just before optional model identity / knowledge cutoff)
- Injects the skill and MCP server index — **once**. `# Capabilities` is the sole index; the expanded SDK reference's `*` skips `meiva.skills` / `meiva.mcps` (`CAPABILITY_SURFACES`) so it renders call contracts only, never a second capability listing

### What the prompt reads, and where

The prompt decides from values. `build_system_prompt` reads the running process once, in `meiva/input_composer/prompt/live.py:read_live_sdk(prompt, home=...)`, with the home its turn context carries: the skill catalog (`meiva.skills.names_under(home)`, the same scan `meiva.skills.names()` makes for the bound context, which a hosted turn does not have), the configured MCP servers (`load_mcp_config(home=...)`), the plugin-declared expansions and the disable entries (the configured `MEIVA_SDK_DISABLE` list followed by the removals applied at run time). Those four facts travel as one `LiveSdk` value, and the decisions over them are functions of values: `sdk_scope.py` (disable matching, `expand_plan`), `skill_selection.py` (`SkillView`, which skills a list selects, the drift diff) and `capabilities.py` (the index text, recall candidates, the drift note). The three modules are `strict` in `meizel.toml`, so a read of the process, the clock or the environment cannot creep back in. Names a configured list cannot resolve are returned, not logged, by the decision; the reader that built the view reports them. Tests build the catalog on disk (real skill folders scanned by the production scanner), hand the resulting `SkillView` in and assert the text; none of them patches `settings`, the install registry or the SDK installation.

### Feature Declaration (`FeatureContributions.system_prompt_sections`)

The builder passes its catalog to sections from `MeivaContext.extensions` after the framework groups.
The public signature and declaration order live in
[Feature Contributions](../../../../meiva_builtins/features/docs/contributions.md).

### Framework built-in sections

`FRAMEWORK_SECTIONS` registers the Conduct group first and the Capabilities group
last; the Capabilities group lives in `capabilities.py` and is registered by
`system_prompt` so the render order stays the reading order. Every framework
section takes the same frozen `SectionInputs` (`meiva/input_composer/prompt/live.py:SectionInputs`:
the agent slices, the model catalog and the `LiveSdk` read) and ignores the parts
it does not need, so a registered section can never be called with the wrong
shape. Feature sections keep their declared `(slices, catalog=...)` contract. Each section's
wording and toggle: [framework built-in sections](framework-sections.md).

### Capability index freshness

The rendered index is a snapshot over an uncached filesystem scan, so a skill
installed mid-window is reachable by name before the listing names it;
`state.capabilities.indexed` and a framework `before_llm` drift hook close that
gap. [Capability index freshness](capability-index-freshness.md).

## Entry Points

- `meiva/input_composer/prompt/system_prompt.py:build_system_prompt(extensions, slices)` — Build the complete prompt
- `base/agents/context/extensions/__init__.py:FeatureContributions` — what a feature's `contribute()` declares
- `meiva/input_composer/prompt/capabilities.py:capabilities_section(view, servers)` / `meiva/input_composer/prompt/skill_selection.py:resolve_prompt_skills(wanted, view)` — the `# Capabilities` index and the name→skill resolver it shares with the preloaded-skills note
- `meiva/input_composer/prompt/skill_selection.py:indexed_skills(view)` / `index_drift(known, view)` — what the index covers right now, and the diff against a snapshot of it; `meiva/input_composer/prompt/live.py:skill_view(prompt, home=...)` reads the view
- `agent/graph/hooks/capabilities.py:newly_installed_skills` — the `before_llm` hook that names skills installed since the index was built
- `agent/graph/_init_context.py:init_context_node()` — caller of `build_system_prompt()`, and where the snapshot is recorded

## Notes

- System prompt + history messages + current turn output = LLM call
- The prompt text is directly aimed at the agent (audience = agent, not developer), must be all English, and must not expose internal implementation names
