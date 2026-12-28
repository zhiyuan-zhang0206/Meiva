# Framework built-in sections

These are about Meiva Harness's own tools and loop. The working rules that hold on every harness (Keep
It Simple, replying to the user, memory, workspace files, handing out work, working across turns, caution, temporal awareness and the rest) come from the
Multi-Harness Runtime: [Standing context and Recall](../../../../../meiva_meta_harness/docs/agents/harness/recall.md).

**Conduct group**:
- `_prefer_sdk_section` — "Prefer SDK"
- `codeact_section` (in `meiva_harness/input_composer/prompt/_codeact.py`, registered by `system_prompt`) — "CodeAct — batch work into fewer calls": batch known operations when no intermediate review is needed. Toggle `prompt_codeact_enabled` (default on; explicit cluster settings and per-agent overlays can disable it).
- `ui_delivery_section` — Deliver through the UI; `prompt_ui_delivery_enabled` (shared floor off)
- `_long_commands_section` — How to run a command that outlives one call.
- `agent_workspace_pointer` — That relative paths resolve in the workspace, and where the history dump is. The path and the files the Agent keeps there come from the Multi-Harness Runtime. Pure text over the slices; the assembler touches no file (the host creates the workspace folder at boot and the agent-ID note resolves it).

**Capabilities group** (lives in `capabilities.py`, registered by `system_prompt` so the render order stays the reading order):
- `capabilities_section(view, servers)` — The skill + MCP index, a function of the `SkillView` and the configured servers the assembler read once. Each skill entry carries its description and `SKILL.md` path (`base.packages.skills.names:skill_md_path`, matching `meiva.help`). `*` selects the full catalog, folding unmentioned descendants under real entry skills with counts and inspection paths while explicit sub-skill or `<namespace>.*` entries alongside `*` (default `*,meiva-workflow.*`) unfold in place. Namespace-only folders retain leaves. Explicit lists without `*` render every selected entry; all skills stay reachable through `meiva.help(meiva.skills)`.
- Header prose names only the halves actually rendered.
- Descriptions flatten to one line, capped at 300 characters. The initial index has no total cap.

Parent: [System Prompt](system-prompt.md).
