# Model Presentation

Model IDs remain the exact stored and request values. A shared presentation
helper (`modelLabel`, `ui/web/src/lib/contracts/models.ts`) renders
human-readable names in the inspector and the sidebar hover card:
`gemini-4-argon` becomes `Gemini 4 Argon`, `claude-fable-5-1` becomes
`Claude Fable 5.1`, `claude-fable-5-2-fast` becomes `Claude Fable 5.2 Fast`,
and `gpt-6.1-sol` becomes `GPT 6.1 Sol`. A label names the canonical model ID
(`normalizeModelId`, the backend's `normalize_model_id` rule from
[Which models a harness runs](../../../../../meiva_meta_harness/docs/agents/harness/harness-models.md)):
Claude Code's `[1m]` context-window selector is not part of a model's name, so
`claude-fable-5-2[1m]` reads `Claude Fable 5.2` too. No component renders a raw
model ID. Effort is shown as `High`, `Extra High`, or the other readable level
names (`reasoningEffortLabel`); the wire value stays `high`, `xhigh`, and so on.

Harness names follow the same rule: the wire value is snake_case and
`harnessLabel` (`ui/web/src/lib/harness/harness.ts`) shows the CLI's own name. The
wire value set (`HARNESSES`) is generated into
`lib/contracts/constants-generated.ts` from the backend `Harness` enum
(`scripts/codegen/dump_frontend_constants.py`, kept fresh by the
`constants-codegen-fresh` hook).

Parent: [Frontend Components](frontend-components.md).
