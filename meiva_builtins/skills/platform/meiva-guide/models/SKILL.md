---
name: models
description: "Selects registered LLMs and config overlays for Meiva workers. Use when choosing a worker model, reasoning effort, or speed tier."
---

# Model Selection — choosing a model, effort and speed tier

You pick a worker's model at spawn time:

```python
meiva.agents.spawn(
    prompt="...",
    label="<role>",
    config_overlay={"llm_model": model_id, "reasoning_effort": effort},
)
```

Every spawn names `llm_model` explicitly; `reasoning_effort` is one of that model's
effort levels, and `harness` (`meiva`, `claude_code`, `codex`, `antigravity`)
defaults to the parent's. Choose under the
model and provider policy in shared memory, when one is recorded.

This skill carries judgment that holds whichever models are registered. It names
no model as preferred, required or forbidden; that policy lives in the places
listed under "Where policy lives".

## Where model ids come from — read the roster, never remember one

There is no models CLI or SDK listing. Read the current roster from its source:

- **Native (`meiva`) harness** — the static catalog built by
  `meiva_harness/lm/providers/registry.py` (`build_model_catalog`) from each provider's
  `meiva_harness/lm/providers/<vendor>/provider.py` declarations. Each `ModelSpec`
  carries `spawnable`, `superseded_by`, `context_window`, `effort_levels`,
  `media_types` and `fast_of`. A model is selectable iff `spawnable=True`. Prices
  live only in `base/lm/pricing/pricing_catalog_archive.json`.
- **External harnesses** — `meiva harness status` probes each local CLI's install
  and login and prints the models it reports, with their effort levels and default.

A spawn, `meiva agents configure` and a self restart check the model and effort
against the target machine's roster for that harness. An id or effort it does not
list is refused at once, and the error names the ones available.

## Where policy lives

Which models the user wants used, and which are stopped, is configuration,
not skill text:

- A **per-agent config** (the spawn overlay, or
  `meiva agents configure <id> --model <model> [--reasoning-effort <level>]`) pins
  one agent.
- The catalog's flags express availability: `spawnable=False` cannot be
  selected, and `superseded_by` marks an old model whose existing configs keep
  working.

When the user names a model to use or avoid, that instruction is theirs to give
per task or to record in configuration; confirm the id is on the roster before
using it.

## Inference speed is part of the model ID

Select a Fast service through its independent roster ID (for example,
`gpt-6.1-sol-fast` or `claude-opus-5-5-fast`). It has its own price row and
usage identity; no additional Fast toggle is needed. Providers may serve the
same underlying model with a speed parameter. MiMo UltraSpeed already has a
native model ID. A spawn's `config_overlay` can pin any authorized ID; effort
still controls reasoning independently of inference speed.

Do not assume switching speed preserves the prompt cache. Claude explicitly
invalidates system and message caches when switching Fast/Standard; its tools
cache can remain valid. OpenAI documents cache routing and retention but does
not promise cross-speed reuse. Inspect reported cache-read tokens. Faster
inference can shorten a reasoning-heavy critical path; changing the ID does
not prescribe more progress reports or polling.

Fast services are priced for speed; weigh them against cost like any other
choice. Claude Fast requires account access to its research preview. Usage and
billing follow the actual service receipt, including OpenAI downgrades to
Standard.

References: [Claude caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching),
[Claude Fast](https://platform.claude.com/docs/en/build-with-claude/fast-mode),
[OpenAI Fast](https://developers.openai.com/api/docs/guides/fast-mode),
[OpenAI caching](https://developers.openai.com/api/docs/guides/prompt-caching)
(checked 2026-10-07).

## Reasoning effort

Effort sets reasoning depth independently of the model and of inference speed.
Each roster entry lists the levels it accepts (`effort_levels`); a
level outside that list is rejected, so read the entry rather than assume a
vocabulary. Higher effort costs more tokens and time; raise it for a task that
needs depth, not by default.

## Pareto dominance

Among the registered models, one dominates another when it is strictly smarter
at the same or lower cost, or equally smart at lower cost. Choosing a dominated
model is a mistake rather than a preference, so when two roster entries compare
that way, take the dominating one unless a stated constraint (a capability such
as vision, context window, speed, or the user's instruction) rules it out. A
`superseded_by` entry on the roster says the registry already made that
comparison. Compare on the live prices and capabilities, not on remembered ones.

## Spending: decomposition, verification, cost

Complexity is best absorbed by structure before it is absorbed by a more
expensive model. Three questions decide how much structure a sub-task gets:

1. **Open-ended judgment, or bounded procedure?** Split open-ended work into
   smaller, checkable steps first; a bounded procedure can run as one step.
2. **Blast radius of a wrong answer?** Large → add a verification wave (an
   independent cross-check, or peer review between agents) before trusting the
   result, rather than trusting one unverified output.
3. **Volume?** N parallel workers multiply cost by N — batch the work and
   converge. One-off calls barely matter.

## Looking at media: `meiva.self.attach` or `meiva.understand`

Both reach a model that can read the file; they differ in where the pixels go.
(`meiva.self.attach` is for native-harness agents; an agent on Claude Code, Codex
or Antigravity reads images and files with its CLI's own read tools.)

- `meiva.self.attach(path)` puts the file in your own context: you see it
  natively at your next step, and it stays in the conversation. It needs a
  model that can receive that file type; the roster entry lists the media types.
- `meiva.understand(...)` has a separate model answer in text, so your context
  stays small, and it can read types your own model cannot. Each content type
  (text, image, PDF, audio, video) has its own model, fixed in
  `meiva_harness/sdk/understand/wiring.py` (`MODELS`): `deepseek-flash` for text and images,
  `gemini-3.8-flash` for PDF, audio and video. A model's `media_types` in the
  catalog lists what it accepts.

## Don't

- Don't hand an open-ended judgment task to any model and trust the output
  unverified — pair breadth with a cross-checking wave.
- Don't reuse a model id from an old spawn, chat or doc without checking it
  against the roster.
- Don't write model policy into skills; keep it in per-agent configuration and
  the catalog's flags.
