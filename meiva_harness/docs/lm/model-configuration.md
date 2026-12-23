# Effective Agent Model Configuration

Every fresh spawn explicitly names `llm_model`. Specify
`reasoning_effort` when the selected model has effort levels. A fresh child
that explicitly selects its parent's model on the same harness may reuse the
parent's effort. Reasoning effort has no cluster default. `reasoning_effort`
remains a Settings field only as the per-agent pin (`scope="agent"`, read-only
in the cluster settings).

`validate_model_config` checks Meiva Harness catalog membership and exact effort on
`Harness.MEIVA`, while admitting non-blank string `llm_model` and string/empty
`reasoning_effort` (still rejecting internal `decision_models`) on external
harnesses, whose CLIs own their model ladder; `validate_model_launch` adds the provider key held
in the caller's `ProviderKeys` for Meiva Harness execution. Self restart commits the
config edit and restart inbound together before raising `AgentRestart`.

Catalog membership belongs to admission, using the corresponding Installation or
request owner.

Tuning resolution receives explicit values from its caller. A display caller in
a profile without the owning settings domain supplies no explicit value and
resolves the model layer over the shared floor. An explicitly empty effort is a
real override selecting provider defaults. Agent override slices also feed
model construction; display and runtime must not resolve
different values for the same supplied layers.

Per-model-defaultable settings fields use `None` as their default rather than inspecting Pydantic's `model_fields_set`; the `None` sentinel travels uniformly as data. In `DEFAULT_TUNING`, `auto_compact_fraction=0.4` and `compact_reminder_fraction=0.3` scale with `context_window` (`auto_compact_ceiling_tokens=0` disables an absolute cap), `llm_stream_inter_chunk_timeout_seconds=300.0` tolerates normal mid-stream silence during omitted thinking or tool-call generation while `llm_stream_total_timeout_seconds=3600.0` bounds drip-feeding streams, `prompt_user_tone_enabled=True` applies by default (style guidance renders for Gemini models and Meiva-hosted Codex sessions). On `ModelSpec`, `max_output_tokens` is required on Anthropic-protocol bindings (`claude`/`deepseek`) because `langchain-anthropic` otherwise falls back to 4096 and truncates thinking mid-turn; `extended_thinking_only` marks Claude models that accept only `budget_tokens` and reject `effort`; `thinking_always_on` marks models whose reasoning cannot be disabled on the wire (`kimi-k3`/`kimi-k3.1-pro*`, `glm-5.3*`); `superseded_by` hides a still-spawnable model in the Meiva Harness picker in favor of its replacement; and `unavailable_fallback` routes a non-spawnable withdrawn model to a spawnable replacement at construction and overlay write time without retrying dynamic provider errors.

Regression assertions: [test contracts](../../../meiva_harness/lm/tests/packages/lm/docs/contracts.md#explicit-tuning).
