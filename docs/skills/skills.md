# Skill System

## What It Is
Skills are Meiva's lightest-weight extension mechanism — pure markdown instruction packages, lazy-loaded by agents on demand. Each skill directory contains a `SKILL.md`: YAML frontmatter declares metadata, the body is an operation guide. Skills hold no runtime state, alter no behavior, and inject no hooks — "manuals consulted when needed".

## Core Responsibilities
- **Instruction dispatch**: `meiva.help(meiva.skills.<path>)` shows a skill's name, description and SKILL.md path (the agent reads the file for the body); nested paths like `meiva.skills.meiva_guide.mcp`. Directories and every displayed name are dash-separated (ecosystem-standard), and the display identifier (composer commands, CLI) joins namespace segments with `:` (`meiva-guide:mcp`); agent-visible text always spells the underscore Python projection (`meiva.skills.meiva_guide.mcp`), folded by `base/packages/skills/names.py` — see [Skill System](../../meiva/skills/README.md) "Naming".
- **Discovery (index)**: `skills_to_inject_into_system_prompt` on the agent slices defaults to `'*'` — **every** loaded skill (nested paths included) gets **name + one-line description** in the system prompt's `# Capabilities` section, each line spelled as the loadable Python path (`meiva.skills.meiva_guide.mcp`, from `target()`) so it pastes straight into `meiva.help(...)`, which is the prompt's ONE skill index (`MEIVA_SDK_EXPAND`'s `*` deliberately skips `meiva.skills` / `meiva.mcps` so the expanded SDK reference does not render a second one). An explicit list NARROWS a single agent's index below the catalog — it hides entries from the index only; `meiva.help(meiva.skills)` still lists the whole catalog and any skill stays reachable by name. Consulting the index is the first step of the delegation check — the prompt's only mandatory-flagged process — because an agent that has not read it cannot know it is rebuilding a skill it already has. **Full body is never injected** — the agent reads the SKILL.md whose path `meiva.help` shows. The index is rendered into the SystemMessage, so it is a **snapshot** built once per context window, while the catalog under it is an uncached filesystem scan: `state.capabilities.indexed` records what the snapshot covered and a framework `before_llm` hook names anything installed since, so a mid-session install does not stay invisible until the next compact — see [System Prompt](../../agent/graph/docs/system-prompt/system-prompt.md).
- **Preload (full text)**: `skills_to_expand_at_start` on the agent slices (#776, default empty) preloads full SKILL.md text as a system note (same carrier as memory index) at session start and after every compact — for short discipline skills that must take effect from spawn and survive compact (e.g. a role instruction pack); large reference skills stay index-only. Both lists are `per_agent` overridable via spawn/restart config_overlay, and both are `lifecycle: "frozen"` — an agent's skill set is resolved once at its spawn and replayed for its life, so changing the cluster default arms only newly spawned agents, never running ones mid-task. See `base/host/env/agent_slices.py`.

## Origin Axis: Core Built-in vs Instance Side
Skills have two sides:
- **core built-in** distributed with Meiva code — `<repo>/meiva_builtins/skills/` or feature-carried — loaded straight from the code tree ([Skill sources](skill-sources.md)). The skills catalog below is all this type (exception: `meiva_memory`, feature-carried); feature-carried skill nodes hang under their feature subtrees — [meiva_fleet](../../meiva_builtins/features/fleet/docs/skills/skills.md) / [meiva_memory](../../meiva_builtins/features/memory/skills/README.md).
- **instance side**: hand-placed in `~/.meiva/skills/`, or carried by an operator's own private repo; **not enumerated in this core tree** — an instance-only skill has no node here by construction.

## Core Built-in Skills
Every core built-in skill is a self-contained directory under `meiva_builtins/skills/<group>/<name>/` — code and docs live together, and the four source-tree groups (`practice`, `coordination`, `platform`, `integrations`) only keep the parent directory under its entry budget: each skill mounts at the tree root under its own name, so a group never reaches a skill's identity. The full catalog, grouped by what each does (communication, ops/scheduling/lifecycle, orchestration, self-improvement, web/media) with one line + a link per skill: [Skills index](../../meiva_builtins/skills/README.md) (`meiva_memory` is feature-carried, listed under its own feature subtree instead).

Meiva Guide is the shared use/deploy/operate/extend package for humans and
internal/external agents. Its sub-skills own modification layers, package
installation, schedules, and external-agent execution.
Capability/timescale calibration is a sub-skill of `meiva-workflow`.

## Skill Sources
Built-in skills load straight from the code tree (`meiva_builtins/skills/` and feature-carried skills); `~/.meiva/skills/` holds user-added skills only, and a user skill named like a built-in is refused: [Skill sources](skill-sources.md). The repo's `.agents/skills/` project skills are NOT converged — project-local mount only: [Project-local skills](project-local.md).

## Skill Structure
`SKILL.md` = frontmatter (`name` + `description`) + a markdown body; `description` is the capabilities line in the system prompt. This format **is** the [Agent Skills](https://agentskills.io) open standard — a Claude Code skill folder installs unmodified: [Agent Skills Standard Compatibility](agent-skills-standard.md).

`skill-creator` owns catalog-audit criteria: precise descriptions, shared
decisions in the entrypoint, and conditional procedures/examples in references
with explicit read conditions. Its offline cases distinguish metadata selection
and instruction navigation from actual runtime behavior.

## Key Dependencies
- [System Prompt — System Prompt](../../agent/graph/docs/system-prompt/system-prompt.md) — the capabilities section that indexes them (whole catalog by default)
- Discovery/merging in `meiva/skills/__init__.py` (`_scan_tree` / `_mount` / `_flatten`); `meiva/sdk_surface/skill_sources.py` is just a registry for feature skill-root providers (project-local roots from `meiva_code`) (register/clear/roots), **unrelated to agents-contract**

## Entry Points
- `meiva/skills/__init__.py` — scans the code tree's built-ins, `~/.meiva/skills/` and provider roots, merges the skill tree; `help()` loads SKILL.md by path
- `base/packages/skills/skill_tree.py` — `builtin_skill_dirs` (the one enumeration of built-in skills, shared with the external-harness converge) and the mount order
- `meiva/__init__.py` — integrates skill docs in `help()`

## Notes
- Skills are the most suitable extension point for user customization — just create a markdown directory; no version management, no dependency resolution — pure filesystem convention
- Skills do not participate in agent process startup; loaded only when the agent calls `help()`
- `meiva-guide` and `meiva-workflow` contain nested sub-skills. Their root OKF nodes index the hierarchy. Larger sub-skills with bundled execution resources may keep a local detail node; a node per sub-skill is not required. Feature-carried skills keep their own nodes.
