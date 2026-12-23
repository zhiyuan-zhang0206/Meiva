# Model Context Budget

- `resolve_context_budget(model, *, catalog)` → `ContextBudget(max_context_tokens, soft_compact_tokens, hard_compact_tokens)`: hard = `min(auto_compact_fraction × window, auto_compact_ceiling_tokens)`; soft = `compact_reminder_fraction × window` (scaled down when the ceiling bites). The shared floor is soft 30% / hard 40% of each model's own window (`DEFAULT_TUNING` 0.3/0.4, ceiling 0 = no cap). The `deepseek-flash` declaration pins 0.374/0.512 on its 1M window (374k/512k), retaining the 2026-08-29 user decision; a model's `ModelSpec.tuning` is the only place that sets these thresholds; registry entry ⇒ correct thresholds, no parallel table. Unregistered models raise `UnknownModelWindowError` (compact hook bubbles it; display degrades to 0/0/0).
- `latest_input_tokens(messages)` → `input_tokens` from the latest AIMessage with `usage_metadata` (provider's true occupancy), `None` if absent (first turn/post-compact).
- `context_occupancy(messages)` → that reading, or chars/4 when it is absent. Shared by the compact trigger (`meiva_harness/agent/graph/hooks/compact.py`, Option Y) and the reading a compact command reports — one unit for gauge/scale/trigger.

Regression assertions: [test contracts](../../../../meiva_harness/lm/tests/packages/lm/docs/contracts.md#scaled-budget).
