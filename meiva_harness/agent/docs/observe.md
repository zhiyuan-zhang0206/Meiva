# Observability

## What it is
`meiva_harness/agent/llm/usage.py` preserves the main-conversation `log_llm_usage()` entry point
and delegates accounting to `meiva_harness/lm/usage/__init__.py`. The completed graph turn supplies
its required `agent_id`; cost accounting does not infer an owner from ordinary logs.
The shared emitter records input tokens, cache hits, output tokens, reasoning tokens, usage-time price,
and `usage_kind` for every metered LLM path.

## Core Responsibilities
- **Standardized usage extraction**: reads the one checked reading kept on the reply (`meiva_harness/lm/usage_reading.py:usage_of`), whichever provider sent it
- **Reasoning token tracking**: Anthropic thinking_tokens and OpenAI reasoning_tokens unified mapping to `reason` field
- **Model tagging**: `model` parameter written into event payload for `/api/stats/dashboard` windowed cost aggregation by model
- **Turn-by-turn reasoning decrease monitoring**: turn 1 has long reasoning, subsequent turns' reasoning is transparently echoed into input (cache hit), reasoning volume decreases monotonically

## Key Dependencies
- [Language Model Provider Layer](../../docs/lm/lm/lm.md) — `meiva_harness/lm/usage/__init__.py` prices and books a reply's usage reading

## Entry Points
- `meiva_harness/agent/llm/usage.py:log_llm_usage(msg, model, agent_id=...)` — called after each LLM invocation

## Notes
- Log format uses `[bracket]` prefix convention for easy grep
- Cost calculation is not in the facade — pricing is the single source of truth in `base/lm/pricing/__init__.py`
