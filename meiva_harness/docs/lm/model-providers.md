# Model providers

> **Status: implemented.** Core registers no provider bindings or chat models at
> import. The built-in providers live under `meiva_harness/lm/providers/<vendor>/`, one
> static registry (`meiva_harness/lm/providers/registry.py`) lists them explicitly, and
> they are the sole source of chat models, builders, API-key declarations,
> effort vocabularies, vision fallbacks, stop vocabularies, and current prices.
> They replace the former `lm_*` plugin providers: there is no discovery,
> enable switch or manifest for providers.

## Constraint: a provider adds access, never routing

A provider makes one vendor's models nameable. It never decides which
model an agent runs on. Model choice happens at spawn; no provider hook observes
a request and swaps models after a failure or according to cost or load. This is
the standing non-goal in
[`docs/conventions/non-goals.md`](../../../docs/conventions/non-goals.md) and
[`docs/decisions/engineering/design/simplification/2026-07-29-no-runtime-model-routing.md`](../../../docs/decisions/engineering/design/simplification/2026-07-29-no-runtime-model-routing.md).

The provider contract enforces that boundary:

- A composition root builds its catalog at startup, outside the turn loop.
- `build(ctx)` receives construction inputs, not the caller, agent, error
  history, budget, or a list of fallback candidates.
- The prefix map is flat. Duplicate or nested prefixes fail at registration;
  there is no precedence order from which a fallback chain could emerge.

## Model invocation

`build_chat_model()` returns an unbound chat model; the internal
`build_chat_model_bound()` companion also returns the selected provider binding.
Agent streaming and compaction bind `execute_code` at the call site and send
the complete message prefix, including the original SystemMessage. Gemini
uses the provider's implicit caching through the ordinary model API.

Core owns total deadlines, cancellation, stream-stall recovery and usage
accounting. It has no explicit CachedContent lifecycle or cache-stale retry.
Compaction invokes once per caller attempt.

## Current ownership

Core owns only the extension and normalization mechanisms:

- `catalog/provider_contract.py` owns the lightweight `ProviderBinding`, `BuildContext`,
  `AttachPolicy`, and fail-fast registration declaration types.
  `provider_api.py` exposes the same objects to providers alongside key and model
  helpers; SDK imports consume the declaration owner without loading this API.
- `providers/registry.py` names every built-in provider and installs their
  declarations into a fresh `CatalogBuilder` for each explicit catalog
  (`build_model_catalog(*, home)`). An Installation or service root retains that
  immutable result.
- `registry.py`, `factory.py`, and `stop.py` assemble provider data
  into provider-agnostic views and behavior using the supplied catalog.
  They do not retain a module-wide provider image.

The built-in set, all always installed:

| Package (`meiva_harness/lm/providers/`) | Prefix | Client binding | Stop vocabulary owner |
|---|---|---|---|
| `alibaba` | `qwen3.8-` | `ReasoningContentChatModel` | `openai` (`openai`) |
| `anthropic` | `claude-` | `HistorySafeChatAnthropic` | `anthropic` (`anthropic`) |
| `deepseek` | `deepseek-` | `DeepSeekChatModel` | `anthropic` (`anthropic`); schema output uses `openai` (`openai`) |
| `google` | `gemini-` | `GeminiChat` | `google` (`google_genai`) |
| `grok` | `grok-` | `OpenAIChat` Responses API | `openai` (`openai`) |
| `moonshot` | `kimi-` | `MoonshotChat` | `moonshot` (`moonshot`) |
| `openai` | `gpt-` | `OpenAIChat` Responses API | `openai` (`openai`) |
| `xiaomi` | `mimo-` | `ReasoningContentChatModel` | `openai` (`openai`) |
| `zhipu` | `glm-` | `ReasoningContentChatModel` | `openai` (`openai`) |

Stop vocabulary is client-class scoped, not model-prefix scoped. The
`model_provider` value emitted by `ChatAnthropic` is `anthropic`, so the
Anthropic registration also classifies DeepSeek. The OpenAI registration
also classifies Grok, which uses `OpenAIChat`. `ReasoningContentChatModel`
subclasses `ChatOpenAI`, so the OpenAI registration also classifies Alibaba,
Xiaomi, and Zhipu. A binding that reuses one of those clients omits
`stop_spec`; a client with a distinct emitted key owns one registration.

DeepSeek uses its Anthropic-compatible endpoint for ordinary chat and tools.
`with_structured_output(method="json_schema")` uses the same configured model on its
Responses endpoint, submitting a native schema with strict mode and retaining raw usage.
This transport belongs to the provider; feature callers do not construct vendor clients
or change model selection. The provider's
schema-adherence guarantee has limits.

## Loading and startup

Each provider package exposes `PROVIDERS` as a module-level tuple in its
`provider.py`. `provider.py` may
import `base` and installed LangChain packages, never `meiva` or `agent`,
because Host, labeler, and eval processes load it without an agent runtime.

`build_model_catalog(*, home)` installs every listed provider in a fixed order
into a fresh builder and returns a complete immutable value. It retains no
process catalog slot and has no enable or disable filter. The one extension
point is the registry's list: a new vendor is a new package plus one line there.

Host, service, CLI and SDK installation roots retain that value and pass its
views to their consumers. Model resolution, pricing, media selection and DTO
admission never reconstruct an owner. Known declaration errors preserve typed
registration failures (a prefix claimed twice fails fast); unexpected Python
errors retain their original object and traceback. No failed attempt publishes a
partial catalog.

## Decision providers

Decision models are not declared here: their providers and catalog are `base/lm/decision/`.
`build_model_catalog(home=...)` carries that catalog as `ModelCatalog.decisions`, which no chat
path reads; see [Decision Models](../../../base/lm/decision/docs/decision-models.md).

## Provider contract

A `provider.py` declares `ProviderContribution(binding, models)` values in `PROVIDERS` and each catalog construction installs them into its own builder. The literals may live in sibling modules of the same package — `models=MODELS` — so a provider whose model list outgrows one file spreads it without changing what it declares. Each declaration is:

- `ProviderBinding` declares the dispatch prefix, display name, credential name,
  builder, provider-wide effort ladder, vision fallback, optional attachment
  policy, optional client-class `StopSpec`, and an optional stable provider-key
  override. Attachment policies keep provider-specific byte, image-dimension,
  and PDF wire-shape rules out of core; an absent policy uses core defaults.
- Each `ModelSpec` owns model-specific availability, context, output cap,
  knowledge cutoff, effort ladder, tuning defaults, identity, and media types.
- Installation validates prefix ownership, model-prefix/provider agreement,
  spawnable facts, current prices, effort defaults, and Anthropic-protocol
  output caps before the binding becomes available.

The current Opus, Sonnet, Sol, Astra and Helium successors are `claude-opus-5-6`,
`claude-sonnet-5-6`, `gpt-6.2-sol`, `gpt-6.3-astra` and `gemini-helium`. Their predecessors remain spawnable for existing agent
configurations and are hidden only from the spawn picker. Opus and Sonnet 5.5 and
5.6 reject `thinking.type=disabled`, so the Claude builder ignores that request and uses
adaptive thinking. GPT-6.1 Sol, both GPT-6.2 tiers, and GPT-6.3 Astra reject
explicit `none` effort. Graded effort must exactly match the selected model's declared options; unsupported grades
fail at spawn and construction boundaries. Internal binary thinking-disable
requests use the lowest supported GPT effort when disabling is unavailable.

`ProviderBinding.key_env` names the key required by the provider. The host
validates model launches with the keys from its
[host credentials file](../../../base/host/env/credentials.py). Meiva SDK consumers
resolve the same file at first use. The [process table](../../../base/host/env/processes.py)
carries launch facts, including the host home used to locate the file.

The builder is plain Python deliberately: provider wire behavior is the place
where a closed schema becomes restrictive. It must return an unbound
`BaseChatModel`, fail immediately on a missing key, preserve each provider's
established effort behavior (including GPT's verbatim pass-through), and honor
the shared thinking switch according to provider capability.

## Prices

Providers declare no prices. `pricing_catalog_archive.json` holds official
provenance, effective periods, token tiers, recurring UTC windows, and scheduled
future price windows for every chat, decision and embedding model; see
[LLM Billing Catalog](../../../base/lm/pricing/docs/pricing.md). Runtime never
scrapes a pricing page, and switches to a scheduled rate at the declared instant.

## Boundary rationale

Deployment-physics extension points stay in core; vendor bindings are plain
packages under `meiva_harness/lm/providers/`. Providers were plugins until the dynamic
plugin engine was retired
([architecture decision](../../../docs/decisions/2026-12-17-five-station-post-pg-architecture.md)):
an explicit list replaces discovery,
manifests and a per-provider toggle. The catalog, registry, normalization, and fail-fast
invariants are unchanged.

`MEIVA_LLM_OVERRIDE` is a test-injection seam: it
replaces the factory and deliberately skips real-key validation rather than
adding a provider.

## Resolved questions

- **Dependencies:** provider dependencies are pinned in Meiva's `pyproject.toml`;
  there is no independent dependency-install mechanism.
- **Repository providers:** every package is a static built-in. Core
  ships the contract and the all-installed set, not fallback providers.
- **Tests:** `meiva_harness/lm/providers/tests` locks the exact prefix set; contract tests
  lock duplicate/nested-prefix rejection, immediate model visibility,
  model/vendor mappings, stop-vocabulary
  ownership, and model views.

## Alternatives rejected

- **Core patches for each vendor:** this couples endpoint-specific builders,
  keys, vocabularies, models, and prices to every deployment and defeats
  provider isolation.
- **A runtime router or fallback list in the provider registry:** an ordered
  candidate set is routing by another name and would also invalidate stable
  provider prompt-cache prefixes during a run.
- **A closed schema for builders:** vendor integrations contain unanticipated
  wire behavior; plain Python behind a narrow documented context preserves the
  boundary without pretending every client can be configured identically.
- **`MEIVA_LLM_OVERRIDE` for real providers:** the override bypasses normal
  provider registration and key validation, which is correct for fakes and
  incorrect for production access.
