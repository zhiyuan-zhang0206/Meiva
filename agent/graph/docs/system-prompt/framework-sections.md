# Framework built-in sections

**Conduct group**:
- `_prefer_sdk_section` — "Prefer SDK"
- `_codeact_section` (in `agent/preparation/prompt/_codeact.py`, registered by `system_prompt`) — "CodeAct — batch work into fewer calls": batch known operations when no intermediate review is needed. Toggle `MEIVA_SYSTEM_PROMPT_CODEACT` (default on; explicit cluster settings and per-agent overlays can disable it).
- `_keep_it_simple_section` — "Keep It Simple"
- `conversation.user_reply_section` — Always-on reply, explicit visibility, language and milestone rules. Every assistant text block starts with `MEIVA_DISPLAY_TO_USER` for content the user needs to see or `MEIVA_HIDE_FROM_USER` for work notes the user can expand in Details. The same rule applies to human and background wakes. Includes `MEIVA_FAST_ACKNOWLEDGEMENT` (cluster default `off`, per-agent `config_overlay` override) selecting either strict silence until results/blockers (`off`) or one concise pre-tool confirmation on new, unambiguous requests sent directly by the human in the conversation, not agent briefs or relays (`on`). See [prompt architecture](../../../docs/prompt-architecture.md).
- `user_tone_section` — `MEIVA_SYSTEM_PROMPT_USER_TONE` gates independent judgment and candid disagreement for Gemini models. A Gemini model launched through Antigravity also receives guidance to match confidence to evidence, give a recommendation with its material trade-offs, and explain exactly what changes when revising a claim.
- `conversation.codex_handoff_section` — The Codex launch handoff adds goal ownership, routine decisions within the authorized scope, and clear recommendations when a consequential change requires a decision. `MEIVA_SYSTEM_PROMPT_USER_TONE` gates its affirmative, conclusion-first style guidance. The behavior applies to Codex sessions launched by Meiva regardless of how the Codex model is selected.
- `_output_conciseness_section` — Output conciseness; `MEIVA_SYSTEM_PROMPT_CONCISENESS` (shared floor off)
- `ui_delivery_section` — Deliver through the UI; `MEIVA_SYSTEM_PROMPT_UI_DELIVERY` (shared floor off)
- `_action_caution_section` — Confirm before irreversible actions
- `delegation_check_section` — Consult capabilities and existing ownership, spawn on the target machine when needed, and proactively parallelize: fork when the child needs this conversation, else a fresh agent from a written brief; a fork does not shrink the parent's window. Omit the index step and renumber when the index is empty.
- `_long_running_operation_section` — Event-driven continuation, scheduled scripts, background commands and durable progress.
- `_temporal_awareness_section` — Time awareness, including the `meiva-workflow.capability-timescale` skill invoke at scheduling, estimation, and feasibility-judgment moments
- `meiva_memory.memory_discipline_section` — Cross-session durable-knowledge behavior
- `_invest_in_the_future_section` — Framework's one cross-domain future-signal rule; `MEIVA_SYSTEM_PROMPT_INVEST_FUTURE` defaults on and selects the smallest closing action for a signal that could improve later work
- `agent_workspace_pointer` — Workspace description (id-free for fork safety; the concrete path is stated by the agent-ID context note). Pure text over the slices; the assembler touches no file (the host creates the workspace folder at boot and the agent-ID note resolves it).

**Capabilities group** (lives in `capabilities.py`, registered by `system_prompt` so the render order stays the reading order):
- `capabilities_section(view, servers)` — The skill + MCP index, a function of the `SkillView` and the configured servers the assembler read once. Each skill entry carries its description and `SKILL.md` path (`base.packages.skills.names:skill_md_path`, matching `meiva.help`). `*` selects the full catalog, folding unmentioned descendants under real entry skills with counts and inspection paths while explicit sub-skill or `<namespace>.*` entries alongside `*` (default `*,meiva-workflow.*`) unfold in place. Namespace-only folders retain leaves. Explicit lists without `*` render every selected entry; all skills stay reachable through `meiva.help(meiva.skills)`.
- Header prose names only the halves actually rendered.
- Descriptions flatten to one line, capped at 300 characters. The initial index has no total cap.

Parent: [System Prompt](system-prompt.md).
