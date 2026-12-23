# Agent Skills Standard Compatibility

## What It Is
Meiva's skill format **is** the [Agent Skills](https://agentskills.io) open standard — `SKILL.md` (YAML frontmatter + markdown body) in a directory that may bundle `scripts/` / `references/` / `assets/`. An unmodified skill folder from Claude Code, Codex, opencode, Cursor or any other client of the standard installs and loads here as published; a skill authored here runs there. There is no Meiva manifest, no conversion step, no wrapper.

## Frontmatter Fields
| Field | Meiva |
|---|---|
| `name` (required) | **honored** — the tree key. Hyphens become underscores in the `meiva.skills` attr path (`code-review` → `meiva.skills.code_review`); a name that is not a Python identifier (e.g. leading digit) is still reachable via `getattr` |
| `description` (required) | **honored** — the index line an agent reads to decide whether to reach for the skill (see [System Prompt — System Prompt](../../meiva_harness/agent/graph/docs/system-prompt/system-prompt.md)) |
| `license` / `compatibility` / `metadata` / `allowed-tools` | **preserved, not acted on** — parsed, kept on disk, and rendered in the SKILL.md body the agent reads. Meiva enforces no tool allowlist: its single tool is `execute_code`, so `allowed-tools` gates nothing here |
| any other key | **preserved, not acted on** — a client's own extension key is not an error |

Only genuinely malformed input fails: no `---` fence, invalid YAML, or a missing `name` / `description`. Encoding is normalized rather than rejected (`base/packages/docs/frontmatter.py`: leading UTF-8 BOM dropped, CRLF/CR folded to LF, closing fence may end the file) — a skill authored on Windows is still a valid standard skill, so the encoding must not be what refuses it.

Two Meiva-side notes for authors:
- The standard's bundled directories carry no SKILL.md, so they stay plain files the agent reads. A **nested** SKILL.md is how Meiva gets sub-skills — a superset of the standard, which other readers simply see as a folder.
- Meiva's own repo-shipped skills are additionally held to an 80-unit `description` ceiling by `scripts/content_lint/lint_skill_descriptions.py`. That is a house prompt-budget rule at merge time, not a load-time constraint on installed skills (the standard's cap is 1024 characters).

## Install Layouts
A third-party skill installs by copying its directory (bare skill: `SKILL.md` at the root) into `$MEIVA_HOME/skills/<name>/`; every top-level directory there loads. Run `meiva skill scan <dir>` first: critical supply-chain findings exit non-zero. A skill named like a built-in is refused (built-ins load from the code tree; see [Skill sources](skill-sources.md)).

## Key Dependencies
- [Skill System](skills.md) — the skill system this compatibility claim is about
- `base/packages/docs/frontmatter.py` — the `---` parser both the runtime loader and the merge-time lint use

## Entry Points
- `meiva_meta_harness/cli/commands/extensions/skill.py` — `meiva skill scan`
- `meiva/skills/__init__.py` — `_parse_frontmatter` (required-field gate over the shared parser), `_mount` (folder tree → namespace tree)

## Notes
- The standard is a *format* contract, not a runtime one: it says nothing about how an agent is given the skill. Meiva's progressive disclosure (description in the system prompt, body pulled on demand via `meiva.help`) is its own choice, and is what makes a large installed set affordable.
- Format tolerance is tested in `meiva/support/packages/docs/tests/test_frontmatter.py`.
