# Compaction thresholds live in the model registry only

## Context

`auto_compact_fraction`, `auto_compact_ceiling_tokens` and `compact_reminder_fraction` were
documented as settable by `MEIVA_*` environment variables and per Agent. Both ways belonged to the
retired config plane. Nothing read the variables, and the Host passes only the model, the
reasoning effort and the disabled SDK modules to the Meiva Harness. Setting a threshold there had
no effect and gave no error.

## Decision

`ModelSpec.tuning` is the one place that sets a compaction threshold, over the shared floor in
`DEFAULT_TUNING`. The three per-agent settings are deleted, and `resolve_context_budget` takes only
the model and the catalog. Tests that need a low threshold pass a catalog that declares it.

## Rejected

- **Connect the settings to the Host config.** A threshold follows from the model's window. No
  deployment has needed a different one per Agent, and the DeepSeek values already live in the
  registry.
- **Keep the per-agent field for tests.** A field only tests can set reads as a working setting.
