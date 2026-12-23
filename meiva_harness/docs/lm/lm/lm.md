# Language Model Provider Layer

`meiva_harness/lm/` — the chat model layer above LangChain, below the agent kernel. Core registers no providers or chat models; the static provider registry (`meiva_harness/lm/providers/registry.py`) lists the built-in packages under `meiva_harness/lm/providers/`, which own every chat binding and model fact. Mechanics: [Provider Mechanics](../provider-mechanics.md); design: [model providers](../model-providers.md).

## Core Responsibilities

### factory (`factory.py`)
`build_chat_model(model, *, catalog, keys, llm_override, overrides)` dispatches through provider-owned prefix bindings:

| Prefix | LangChain Class | Key Env |
|---|---|---|
| `claude-` | ChatAnthropic (+prompt cache) | ANTHROPIC_API_KEY |
| `deepseek-` | ChatAnthropic (Anthropic-compat endpoint) | DEEPSEEK_API_KEY |
| `gemini-` | ChatGoogleGenerativeAI | GEMINI_API_KEY |
| `gpt-` | ChatOpenAI (Responses API) | OPENAI_API_KEY |
| `mimo-` | ReasoningContentChatModel (Xiaomi) | MIMO_API_KEY |
| `kimi-` | ChatMoonshot (`langchain-moonshot`) | MOONSHOT_API_KEY |
| `glm-` | ReasoningContentChatModel (Zhipu) | GLM_API_KEY |
| `qwen` | ReasoningContentChatModel (Alibaba) | DASHSCOPE_API_KEY |

- `meiva_harness/lm/catalog/__init__.py:ModelCatalog` is an immutable value built from the built-in providers (`providers.registry.build_model_catalog()`). A withdrawn model resolves persisted config to its declared spawnable fallback, never after provider failure.
- `validate_model_config()` / `validate_model_launch()` — pre-checks: model registered, explicit effort supported; launch also needs the key in `keys` ([Provider Mechanics](../provider-mechanics.md)), else 400. Effort is exact, never translated.
- [Effective Agent Model Configuration](../model-configuration.md) — effective agent model validation.
- [LM Media Capabilities and Attachments](../media-capabilities.md) — per-model media resolution and attachment packing.
- `MEIVA_LLM_OVERRIDE=mod:factory` injects a fake factory (e2e/multi-instance); key checks skipped. Factories receive `factory(model, *, agent_id)`; None means a non-agent caller.
- `thinking: ThinkingConfig | None` — `TypedDict` for Anthropic extended-thinking (`{"type":"disabled"}`/`{"type":"enabled","budget_tokens":N}`); gemini-*/gpt-* read only `type`, mirroring on/off to reasoning toggles.

### content block shapes (`content.py`)
LangChain types `AIMessage(Chunk).content` weakly as `str | list[str | dict[str, Any]]`. `ContentBlock` (`TypedDict, total=False`) names the shape once, fields implied by `type` (text→`text`; thinking→`thinking`; signature_delta→`signature`; openai reasoning→`summary`; tool_use→`id`/`name`/`input` or `partial_json`; `index`=offset aligning streaming tool-call chunks with snapshots). `content_blocks(content)` runtime-relabels the list branch to `list[str | ContentBlock]`; `reasoning.py` / `compat/openai_reasoning.py` already use them.

### reasoning normalization (`reasoning.py`)
- `to_canonical_reasoning()` — folds OpenAI Responses `{type:reasoning, summary:[…]}` → canonical `{type:thinking}` (claude/gemini native). DISPLAY-only: stored AIMessages keep provider-native form (OpenAI requires verbatim echo).
- `extract_reasoning_tokens()` — `usage_metadata.output_token_details` preferred, else char estimates.

### stop classification (`stop.py`)
- `classify_stop(..., stops=catalog.stops)` → `StopCategory` (NORMAL/TRUNCATED/UNEXPECTED/CORRUPTED) by `model_provider`; provider bindings declare four client-class keys for eight providers (anthropic ← claude+deepseek, openai ← gpt+mimo+glm+qwen, google_genai, moonshot). TRUNCATED retries with raised max_tokens; an unregistered provider key fails.

### billing (`usage.py` + `pricing/__init__.py` + `pricing_catalog_archive.json`) — [LLM Billing Catalog](../../../../base/lm/pricing/docs/pricing.md)
- `usage/` prices each completed provider call and reports it to the Host's usage ledger and the process log. Core/provider manufacturer resolution and catalog pricing are centralized so call sites provide the response, usage kind and their explicit catalog.
- The archive is the only price source; `quote()` returns rates and cost atomically.

### usage — [LLM Usage](../../../lm/usage/README.md)

### provider errors — [LLM Provider Errors](../provider-errors.md)

### context budget — [Model Context Budget](context-budget.md)

### providers
- [Provider Mechanics](../provider-mechanics.md) — provider binding and `key_env`

### Claude Agent SDK bridge
[Provider harness](../../../../base/lm/harness/docs/harness.md) — shared half; unwired.
[Claude harness adapter](../../../../base/lm/harness/claude/docs/claude.md) — Claude adapter.
  delivery contract.

### decision models — [Decision Models](../../../../base/lm/decision/docs/decision-models.md)
- Typed questions answered with probability distributions (`decide()`); their
  catalog is `ModelCatalog.decisions`, disjoint from the chat models.

### compatibility layers — [LLM Compatibility Layers](../../../lm/compat/README.md)

## Notes

- **DeepSeek uses the Anthropic protocol, not langchain-deepseek**: the latter 1.0.1 breaks AIMessages on thinking + tool_calls + streaming (empty metadata → next-round 400s; upstream #34166 OPEN). The Anthropic-compat endpoint (`api.deepseek.com/anthropic`) sidesteps it.
- **max_tokens**: both anthropic-protocol branches (claude / deepseek) pin it explicitly to `ModelSpec.max_output_tokens` — langchain-anthropic falls back to a legacy 4096 for ids it doesn't know, truncating thinking mid-turn. `_validate_registry` refuses a spawnable claude/deepseek entry without the cap; unregistered ids fail fast. OpenAI-style branches leave it unset (those APIs default to the model's own cap).
- **streaming default** (`ModelSpec.streaming`): True, and no registry entry sets False today (kimi-k3's former False was removed — `docs/decisions/engineering/design/simplification/2026-07-25-per-model-tuning-values.md`). Explicit kwarg overrides.
- **model identity** (`ModelSpec.model_identity` → `ModelCatalog.identities`): per-model note injected before knowledge cutoff in the system prompt (`deepseek-flash`, `kimi-*`, `qwen3.8-*`).
- **Anthropic prompt caching**: the claude branch sends one top-level `cache_control` (`{"type": "ephemeral", "ttl": …}`), which caches the system prompt and conversation prefix. The turn model uses the agent's `claude_cache_ttl` (default `1h`; pin `5m` with `config_overlay` for a short, busy worker). Every other caller (`meiva.understand`, web answers, the shared request helpers) sends its prefix once and gets `5m`. A write costs 1.25x input at `5m` and 2x at `1h`; usage reports the two separately and [cache-write pricing](../../../../base/lm/pricing/docs/cache-writes.md) bills each at its own rate. Why: [Claude turns cache for one hour](../../../../docs/decisions/llm/caching/2026-12-22-claude-turns-cache-for-one-hour.md). No facade — submodules imported directly.
- **Qwen**: graded by a token budget, not a level enum, so the knob rides the `enable_thinking` switch (mimo's binary `none`/`high`). The endpoint is the provider constant `DASHSCOPE_BASE_URL` in `meiva_harness/lm/providers/alibaba/provider.py` (`https://dashscope.aliyuncs.com/compatible-mode/v1`); changing workspace or region is a provider change and re-checks prices. Verified live 2026-08-20: thinking-off honored, and the streamed usage frame carries `cached_tokens` → `cache_read`. Explicit `cache_control` tier unwired.

- Key deps: [LLM Interface](../../../agent/graph/llm/docs/llm.md) (meiva_harness/agent/graph/llm/node.py calls `build_chat_model`)

Regression assertions: [test contracts](../../../../meiva_harness/lm/tests/packages/lm/docs/contracts.md#reasoning-visibility).

Construction tests inspect client configuration without making model API calls;
they do not prove current vendor behavior. Provider builders own the wire
translation. Extended-thinking-only Claude uses a token budget; adaptive Claude
uses effort. Qwen uses `enable_thinking` on its compatible endpoint. A caller
disabling thinking takes precedence where the provider supports that switch;
always-thinking models retain their provider-specific warning behavior.
