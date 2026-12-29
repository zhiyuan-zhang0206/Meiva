# System Prompt — System Prompt

## What it is

The Meiva harness system prompt carried in every Meiva Harness LLM call, built **once per context window** — `init_context` renders it when it lays the standing head down (an agent's first wake, and the turn after each compaction), never per turn. Constructed by `build_system_prompt()` in registration order: base guidance → SDK overview → behavior conventions → capability index.

External harnesses use their own provider CLI system prompts. The Meiva Harness
`execute_code` prompt, its feature sections, capability index and standing notes
are not built for them.

## Core Mechanism

### build_system_prompt (`meiva_harness/input_composer/prompt/system_prompt.py:build_system_prompt`)
- The base is the `BASE_SYSTEM_PROMPT` constant in `meiva_harness/input_composer/prompt/_base_prompt.py` (the `{_MEIVA_OVERVIEW}` placeholder injects the SDK overview; `{_SEQUENTIAL_TOOL_CALLS}` takes the sequential tool-call sentence when `prompt_sequential_tool_calls_enabled` is on, default off)—**it never reads `AGENTS.md` at runtime**
- Appends SDK documentation (the output of `meiva.help(meiva)`)
- Assembles `FRAMEWORK_SECTIONS`, `# Workspace`, and the registry's feature sections stably sorted by rank: core behavior → remaining framework & feature behavior sections → `# Capabilities` at the tail (just before optional model identity / knowledge cutoff)
- Injects the skill and MCP server index — **once**. `# Capabilities` is the sole index; the expanded SDK reference's `*` skips `meiva.skills` / `meiva.mcps` (`CAPABILITY_SURFACES`) so it renders call contracts only, never a second capability listing

### What the prompt reads, and where

The Harness asks its SDK adapter for the live namespace overview, the rendered
expansion and the configured skill and MCP indexes. The adapter applies the
installed SDK's disable entries and model-dependent help visibility. The same
adapter classifies skipped expansion entries for the standing warning and reads
the SDK's compact contract. The renderer receives the resulting data as
`PromptSdk`, so prompt assembly can run independently of SDK installation.

### Feature Declaration (`FeatureContributions.system_prompt_sections`)

The builder passes its catalog to sections from `HarnessContext.extensions` after the framework groups.
The public signature and declaration order live in
[Feature Contributions](../../../../../meiva_builtins/features/docs/contributions.md).

### Framework built-in sections

`FRAMEWORK_SECTIONS` registers the Conduct group first and the Capabilities group
last; the Capabilities group lives in `capabilities.py` and is registered by
`system_prompt` so the render order stays the reading order. Every framework
section takes the same frozen `SectionInputs` (`meiva_harness/input_composer/prompt/_inputs.py:SectionInputs`:
the agent slices, the model catalog, the capability index inputs and the rendered SDK expansion) and ignores the parts
it does not need, so a registered section can never be called with the wrong
shape. Feature sections keep their declared `(slices, catalog=...)` contract. Each section's
wording and toggle: [framework built-in sections](framework-sections.md).

### Capability index freshness

The rendered index is a snapshot over an uncached filesystem scan, so a skill
installed mid-window is reachable by name before the listing names it;
`state.capabilities.indexed` and a framework `before_llm` drift hook close that
gap. [Capability index freshness](capability-index-freshness.md).

## Entry Points

- `meiva_harness/input_composer/prompt/system_prompt.py:build_system_prompt` — Build the complete prompt
- `meiva_harness/context/extensions/__init__.py:FeatureContributions` — what a feature's `contribute()` declares
- `base/agents/prompt/capabilities.py:capabilities_section(view, servers)` / `base/agents/prompt/skill_selection.py:resolve_prompt_skills(wanted, view)` — the `# Capabilities` index and the name→skill resolver it shares with the preloaded-skills note
- `base/agents/prompt/skill_selection.py:indexed_skills(view)` / `index_drift(known, view)` — what the index covers right now, and the diff against a snapshot of it; `meiva_harness/input_composer/prompt/sdk_adapter.py:skill_view(prompt, home=...)` reads the view
- `meiva_harness/agent/graph/hooks/capabilities.py:newly_installed_skills` — the `before_llm` hook that names skills installed since the index was built
- `meiva_harness/agent/graph/_init_context.py:init_context_node()` — caller of `build_system_prompt()`, and where the snapshot is recorded

## Notes

- System prompt + history messages + current turn output = LLM call
- The prompt text is directly aimed at the agent (audience = agent, not developer), must be all English, and must not expose internal implementation names
