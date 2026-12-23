# Framework built-in sections

These are about Meiva Harness's own tools and loop. The working rules that hold on every harness (Keep
It Simple, replying to the user, memory, caution, temporal awareness and the rest) come from the
Meta-Harness: [Standing context and Recall](../../../../../meiva_meta_harness/docs/agents/harness/recall.md).

**Conduct group**:
- `_prefer_sdk_section` — "Prefer SDK"
- `codeact_section` (in `meiva_harness/input_composer/prompt/_codeact.py`, registered by `system_prompt`) — "CodeAct — batch work into fewer calls": batch known operations when no intermediate review is needed. Toggle `prompt_codeact_enabled` (default on; explicit cluster settings and per-agent overlays can disable it).
- `ui_delivery_section` — Deliver through the UI; `prompt_ui_delivery_enabled` (shared floor off)
- `delegation_check_section` — Consult capabilities and existing ownership, spawn on the target machine when needed, and proactively parallelize: spawn a fresh agent from a written brief or message an existing idle peer that holds the context. Omit the index step and renumber when the index is empty.
- `_long_running_operation_section` — Event-driven continuation, scheduled scripts, background commands and durable progress.
- `agent_workspace_pointer` — Workspace description (the concrete path is stated by the agent-ID note from the Meta-Harness). Pure text over the slices; the assembler touches no file (the host creates the workspace folder at boot and the agent-ID note resolves it).

**Capabilities group** (lives in `capabilities.py`, registered by `system_prompt` so the render order stays the reading order):
- `capabilities_section(view, servers)` — The skill + MCP index, a function of the `SkillView` and the configured servers the assembler read once. Each skill entry carries its description and `SKILL.md` path (`base.packages.skills.names:skill_md_path`, matching `meiva.help`). `*` selects the full catalog, folding unmentioned descendants under real entry skills with counts and inspection paths while explicit sub-skill or `<namespace>.*` entries alongside `*` (default `*,meiva-workflow.*`) unfold in place. Namespace-only folders retain leaves. Explicit lists without `*` render every selected entry; all skills stay reachable through `meiva.help(meiva.skills)`.
- Header prose names only the halves actually rendered.
- Descriptions flatten to one line, capped at 300 characters. The initial index has no total cap.

Parent: [System Prompt](system-prompt.md).
