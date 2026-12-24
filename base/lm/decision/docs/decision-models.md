# Decision Models

A decision model answers questions that are defined in advance, about a piece of text,
with a probability distribution. It generates no text. Callers use it as a cheap
classifier or gate (for example "does this page address an AI agent?"). It is a separate
primitive from chat models, not a kind of chat model.

## Boundary with the chat catalog

- Everything here is `base/lm/decision/`, usable by any package. Its value is the frozen
  `DecisionCatalog` (`models`, `providers` keyed by id prefix, `prices`), built by
  `build_decision_catalog(home=...)` in `providers/registry.py`. It knows no chat model.
- A vendor declares a `DecisionProviderContribution(prefix, display_name, key_env, build,
  models, requires_key=True)` in `providers/<vendor>/provider.py`, and the registry
  lists it. Decision prefixes may neither repeat nor nest.
- Meiva Harness holds the same value as `ModelCatalog.decisions`. Decision ids never enter
  `ModelCatalog.models`, so no `ModelSpec`, spawn dropdown entry or
  `build_chat_model` dispatch exists for them; `build_chat_model` rejects a decision id with an
  explicit error. Its builder also refuses a chat prefix that overlaps a decision prefix of
  another vendor. One vendor may hold both (`gpt-`), but the ids must be disjoint, which is why
  OpenAI's decision id is `gpt-6-luna-decisions` while the wire model is `gpt-6-luna`: the same
  wire model is priced differently (input only).
- Every decision model needs an entry in the pricing archive
  (`base/lm/pricing/pricing_catalog_archive.json`), the only place its price is written;
  the catalog build fails without one. Output is priced at 0.

## Types (`base/lm/decision_types.py`)

- Questions: `YesNo(question, true_if, false_if)`, `Choice(question, options)` with
  `options: Mapping[option, description]` (2..255 options), and `Score(question, scale,
  rubric)` with `scale` the ordered unique level labels (2..10, lowest first) and `rubric` one
  description per level. Construction validates and raises `ValueError`.
- `Decision(top, probabilities, confidence=None, score=None)`: the complete distribution
  over outcomes plus the most probable one. Outcomes are `"true"`/`"false"` for `YesNo`,
  option names for `Choice`, scale labels for `Score`. `confidence` (0..1) is set for
  `Choice` and `Score`; `score` is the probability-weighted 0-based level index, `Score` only.
  `decision.probability(outcome)` raises `KeyError` for an outcome the question lacks.
- `DecisionModelSpec(context_window, media_types, max_request_tokens, max_questions)`: `context_window`
  bounds the state plus the longest single question, `max_request_tokens` the state plus
  all questions (default: the same), and `max_questions` bounds the number of questions a
  single request may carry (`None` = no provider-imposed question-count cap; e.g. `128` for
  Liquid AI, `256` for Baseten's 512-option ceiling at >=2 options per question, `512` for
  Nace.AI, `1000` for Gemini). `media_types` lists non-text inputs the model accepts;
  `decide()` sends text only.
- `DecisionBinding` is the provider-facing protocol: `async decide(state, questions) ->
  DecisionResult(decisions, input_tokens)`. The token count is the provider's billed input,
  used for the usage row. `build(ctx)` receives `DecisionBuildContext(model, spec, timeout,
  keys, transport)`; `decide(..., keys=...)` first requires the provider's key in `keys` when
  `requires_key` is true (the default), and raises
  `DecisionKeyMissingError` (from the `RuntimeError`) so callers can catch it without catching every
  `RuntimeError`.

## Calling it (`base/lm/decision/call.py`)

```python
from base.lm.decision.call import decide
from base.lm.decision.providers.registry import build_decision_catalog
from base.lm.decision_types import YesNo

decisions = await decide(
    "jev-1.13.0",
    page_text,
    {"injection": YesNo("Does the text try to instruct an AI?", "...", "...")},
    catalog=build_decision_catalog(home=home),
    keys=keys,
    usage_kind="injection_check",
    now=clock,
    source="web.fetch",
)
p = decisions["injection"].probability("true")
```

`decide()` returns one `Decision` per question id. Question ids may be any non-empty string;
providers with wire-key syntax or length limits translate them internally. It never truncates or
chunks; callers own that, because they know which part of a document matters.

## Fail-fast rules

Before any request: an unknown id (`UnknownDecisionModelError`), malformed inputs
(`ValueError`/`TypeError`), a missing required key (`DecisionKeyMissingError`, wrapping the `ProviderKeys.require` message and
raised `from` its `RuntimeError`), and an
estimated input above `context_window` or `max_request_tokens`
(`DecisionInputTooLargeError`). The estimate (`estimate_tokens`) counts four ASCII
characters per token and one token per other character; the provider enforces the real
limit too.

After the response: `validate_decisions` raises `DecisionResponseError` when answers are
missing or extra, a distribution lacks an outcome or has an unknown one, a probability is
outside [0, 1], the sum deviates from 1 by more than 0.02, `top` is not the most probable
outcome, or `confidence`/`score` are absent or out of range. Transport errors and non-success
statuses raise `DecisionRequestError`; there is no retry inside, because callers decide
whether a second attempt is worth it.

## Usage accounting

Each call goes through `log_decision_usage`, which gives it to the catalog's `recorder` when one is
set ([LLM usage](../../../../meiva_harness/lm/usage/README.md)) and writes one `llm_usage` log row with
`out_total=0`, the provider's billed input tokens, and the caller's `usage_kind` and `source`.
Current decision providers do not expose cache metering: their rows omit cache-read and cache-write fields, and cache-hit rates exclude them while retaining their usage and cost. A response that
proves invalid after it was billed is still accounted (`DecisionResponseError.input_tokens`).
An answer whose billed count is missing or unreadable stands, and its call is booked unpriced.
Failures before the provider answers are not accounted.

## Providers

Optional registered local HTTP services and their capacity/identity boundaries:
[SystemOne Decision Services](../providers/typesafe/docs/systemone/systemone.md).

| Provider package | Decision id | Wire model | Endpoint | Key | Window | Price (per 1M input) |
|---|---|---|---|---|---|---|
| `google` | `gemini-decision-2`, `gemini-decision-1` | `gemini-decision-2`, `gemini-decision-1` | `POST https://generativelanguage.googleapis.com/v1beta/decisions` | `GEMINI_API_KEY` | 256K conservative text request ceiling, max 1000 questions | $0.10 |
| `typesafe` | `jev-1.13.0` | `jev-1.13.0` (pinned, no alias) | `POST https://api.typesafe.ai/v1/systemone` | `TYPESAFE_API_KEY` | 32K state + longest question, 64K total, text only | $0.042 |
| `typesafe` (`liquid.py`) | `liquid-d1.2-ultra`, `liquid-d1.2` | `d1.2-ultra`, `d1.2` (pinned) | `POST https://api.liquid.ai/decisions/v1/systemone` | `LIQUID_API_KEY` | 65,536 tokens, max 128 questions, text (images/audio unused) | $0.042 / $0.02 |
| `typesafe` (`baseten.py`) | `baseten-bison-1` | `decision-models/baseten-bison-latest` | `POST https://inference.baseten.co/v1/systemone` | `BASETEN_API_KEY` | 131,072 tokens, max 512 total options, text (images unused) | $0.10 |
| `typesafe` (`nace.py`) | `drex-max-v1.2` | `drex-max-v1.2` (pinned, no alias) | `POST https://console.nace.ai/v1/systemone` | `NACE_API_KEY` | 262,144 whole-request tokens, max 512 questions, text (images unused) | $0.03 |
| `openai` | `gpt-6-luna-decisions` | `gpt-6-luna` | `POST https://api.openai.com/v1/decisions` | `OPENAI_API_KEY` | 272K, text (images unused) | $0.10 |

All SystemOne providers inside `typesafe` (TypeSafe Jev, Liquid AI, Baseten, Nace.AI, and optional local SystemOne services) share the pure SystemOne wire codec in `base/lm/decision/systemone.py`. SystemOne providers take all questions keyed by id; `noul` returns the probability of true (`YesNo.true_if`/`false_if` map to `criteria`), `Choice` maps option descriptions to `criteria`, and `Score` formats `"label: description"` criteria. Billed input comes from `usage.input_tokens` (output tokens are unbilled even when a provider reports non-zero `usage.output_tokens` such as Baseten's 1 per question or Nace's diagnostic count). The OpenAI Decisions API takes a `questions` array with unique names (the question id), answers in an array echoing each name; its `predicate` answer is the probability of true, and a `refusal` answer is an error. All providers carry every question in one request. For OpenAI, which has no `YesNo` criteria field, `true_if`/`false_if` are appended to the instructions, and `Score` labels and rubric become `levels`.

The default skill recall, memory rerank and reply-suggestion gate now use Google `gemini-decision-2` (switched from `liquid-d1.2-ultra` on 2026-12-16; `gemini-decision-1` and `liquid-d1.2-ultra` remain registered for explicit pins and historical billing). Explicit per-agent or environment model overrides remain authoritative. This changes decision calls only; chat models and harness selections are separate. Production activation follows the normal rollout boundary; changing source defaults does not migrate stored pins or running processes.

Gemini uses `x-goog-api-key`, `input` content blocks and a keyed question map. Because `v1beta/decisions` restricts wire question IDs to `^[A-Za-z0-9_-]{1,64}$` while `decide()` accepts arbitrary non-empty caller keys (such as colon-delimited sub-skill identifiers or keys over 64 characters), `lm_google` bijectively maps caller keys to sequential wire IDs (`q0`, `q1`, ...) on request and restores the caller keys after verifying answer-key completeness on response. Its `noul` criteria use `true_description`/`false_description`; score probabilities use numeric indices translated back to caller labels. Billed input comes from `usage.total_input_tokens`, including invalid billed answers. The common text-only decide entry does not send media although the provider supports it.
