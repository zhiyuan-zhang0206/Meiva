# Model providers

> **Status: implemented.** Core registers no provider bindings or chat models at
> import. The built-in providers live under `base/lm/providers/<vendor>/`, one
> static registry (`base/lm/providers/registry.py`) lists them explicitly, and
> they are the sole source of chat models, builders, API-key declarations,
> effort vocabularies, vision fallbacks, stop vocabularies, and current prices.
> They replace the former `meiva_builtins/plugins/lm_*` plugins: there is no
> discovery, enable switch or manifest for providers.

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
  `AttachPolicy`, `PriceRates`, and fail-fast registration declaration types.
  `provider_api.py` exposes the same objects to providers alongside key and model
  helpers; SDK imports consume the declaration owner without loading this API.
- `providers/registry.py` names every built-in provider and installs their
  declarations into a fresh `CatalogBuilder` for each explicit catalog
  (`build_model_catalog(*, home)`). An Installation or service root retains that
  immutable result.
- `registry.py`, `factory.py`, `effort.py`, and `stop.py` assemble provider data
  into provider-agnostic views and behavior using the supplied catalog.
  They do not retain a module-wide provider image.
- `pricing.py` selects provider runtime prices or catalog-only archive prices.

The built-in set, all always installed:

| Package (`base/lm/providers/`) | Prefix | Client binding | Stop vocabulary owner |
|---|---|---|---|
| `alibaba` | `qwen3.8-` | `ReasoningContentChatModel` | `openai` (`openai`) |
| `anthropic` | `claude-` | `ThinkingTokensChatAnthropic` | `anthropic` (`anthropic`) |
| `deepseek` | `deepseek-` | `DeepSeekChatModel` | `anthropic` (`anthropic`); schema output uses `openai` (`openai`) |
| `google` | `gemini-`; decision `gemini-` | `ChatGoogleGenerativeAI` | `google` (`google_genai`) |
| `moonshot` | `kimi-` | `ChatMoonshot` | `moonshot` (`moonshot`) |
| `openai` | `gpt-`; decision `gpt-` | `ChatOpenAI` Responses API | `openai` (`openai`) |
| `typesafe` | decision `jev-`, `liquid-`, `baseten-`, `drex-`, `local-decision-` | none; HTTP SystemOne decision bindings | none |
| `xiaomi` | `mimo-` | `ReasoningContentChatModel` | `openai` (`openai`) |
| `zhipu` | `glm-` | `ReasoningContentChatModel` | `openai` (`openai`) |

Stop vocabulary is client-class scoped, not model-prefix scoped. The
`model_provider` value emitted by `ChatAnthropic` is `anthropic`, so the
Anthropic registration also classifies DeepSeek. `ReasoningContentChatModel`
subclasses `ChatOpenAI`, so the OpenAI registration also classifies Alibaba,
Xiaomi, and Zhipu. A binding that reuses one of those clients omits
`stop_spec`; a client with a distinct emitted key owns one registration.

DeepSeek uses its Anthropic-compatible endpoint for ordinary chat and tools.
`with_structured_output(method="json_schema")` uses the same configured model on its
Responses endpoint, submitting a native schema with strict mode and retaining raw usage.
This transport belongs to the provider; feature callers do not construct vendor clients
or change model selection. See reply-suggestion verification
for the observed limits of the provider's schema-adherence guarantee.

## Loading and startup

Each provider package exposes `PROVIDERS` (chat) and, where it has them,
`DECISION_PROVIDERS` as module-level tuples in its `provider.py`; the
`typesafe` package builds its decision tuple from the operator's local decision
registrations (`typesafe.decision_providers(home=...)`, read from
`<home>/configs/lm_typesafe/config.json`, absent means none). `provider.py` may
import `base` and installed LangChain packages, never `meiva` or `agent`,
because gateway, labeler, and eval processes load it without an agent runtime.

`build_model_catalog(*, home)` installs every listed provider in a fixed order
into a fresh builder and returns a complete immutable value. It retains no
process catalog slot and has no enable or disable filter. The one extension
point is the registry's list: a new vendor is a new package plus one line there.

Gateway, service, CLI and SDK installation roots retain that value and pass its
views to their consumers. Model resolution, pricing, media selection and DTO
admission never reconstruct an owner. Known declaration errors preserve typed
registration failures (a prefix claimed twice fails fast); unexpected Python
errors retain their original object and traceback. No failed attempt publishes a
partial catalog.

## Decision providers

`typesafe` contributes no chat model: it owns only decision providers (hosted SystemOne services — TypeSafe Jev, Liquid AI, Baseten, and Nace.AI — plus optional local SystemOne services), while `google` and `openai` each add a decision provider beside their chat provider. Decision
models are installed into parallel catalog tables and are unreachable from any chat path; see
[decision-models.md](decision-models.md).

## Provider contract

A `provider.py` declares `ProviderContribution(binding, models, pricing)` values in `PROVIDERS` and each catalog construction installs them into its own builder. The literals may live in sibling modules of the same package — `models=MODELS`, `pricing=PRICES`, `with_fast_variants(PROVIDER, FAST_PRICES)` — so a provider whose model list outgrows one file spreads it without changing what it declares; the pricing gate reads the whole package and resolves such names inside it. Each declaration is:

- `ProviderBinding` declares the dispatch prefix, display name, `.env` key,
  builder, provider-wide effort ladder, vision fallback, optional attachment
  policy, optional client-class `StopSpec`, and an optional stable provider-key
  override. Attachment policies keep provider-specific byte, image-dimension,
  and PDF wire-shape rules out of core; an absent policy uses core defaults.
- Each `ModelSpec` owns model-specific availability, context, output cap,
  knowledge cutoff, effort ladder, tuning defaults, identity, and media types.
- Each `PriceRates` owns the complete effective-period, input-tier, and daily-
  window pricing lattice plus official-source provenance and vendor vocabulary.
  Its flat fields remain the current base-tier shortcut.
- Installation validates prefix ownership, model-prefix/provider agreement,
  spawnable facts, current prices, effort defaults, and Anthropic-protocol
  output caps before the binding becomes available.

The current Sonnet, Sol and Astra successors are `claude-sonnet-5-5`,
`gpt-6.2-sol` and `gpt-6.3-astra`. Their predecessors remain spawnable for existing agent
configurations and are hidden only from the spawn picker. Sonnet 5.5 rejects
`thinking.type=disabled`, so the Claude builder ignores that request and uses
adaptive thinking. GPT-6.1 Sol, both GPT-6.2 tiers, and GPT-6.3 Astra reject
explicit `none` effort. Graded effort must exactly match the selected model's declared options; unsupported grades
fail at spawn and construction boundaries. Internal binary thinking-disable
requests use the lowest supported GPT effort when disabling is unavailable.

`ProviderBinding.key_env` is the secret-delivery declaration. The gateway reads
the cluster `.env` during spawn validation, bootstrap relays bindings'
present keys to split runners, and the single-box child allowlist forwards only
declared provider keys. Config images never carry provider secrets.

The builder is plain Python deliberately: provider wire behavior is the place
where a closed schema becomes restrictive. It must return an unbound
`BaseChatModel`, fail immediately on a missing key, preserve each provider's
established effort behavior (including GPT's verbatim pass-through), and honor
the shared thinking switch according to provider capability.

## Pricing catalog and runtime prices

`pricing_catalog_archive.json` is the complete reconciliation ledger. It keeps
official provenance, historical effective periods, token tiers, recurring UTC
windows, and scheduled future price windows for all repository chat models and
catalog-priced services. `gemini-embedding-2` remains catalog-priced because it
has no chat `ProviderBinding`.

Provider `PriceRates` are the runtime source for chat models. When a provider
registers a chat-model price, `pricing.py` removes the overlapping archive row
from its in-memory runtime catalog view and uses the provider's complete lattice.
Both declarations pass through the same parser and selection code; the archive
remains available for independent equivalence tests and bot reconciliation.
`base.lm.pricing.archive.load_archive` reads `pricing_catalog_archive.json` and `CatalogBuilder` takes the parsed archive.
Runtime never scrapes a pricing page.

Future effective boundaries stay explicit in both the archive and generated
provider declarations. The bot reports upcoming changes, and runtime switches at
the declared instant without waiting for another bot run.

## Boundary rationale

Deployment-physics extension points stay in core; vendor bindings are plain
packages under `base/lm/providers/`. Providers were plugins until the dynamic
plugin engine was retired
([architecture decision](../../../docs/decisions/2026-12-17-five-station-post-pg-architecture.md)):
no host used the per-provider toggle, so an explicit list replaced discovery,
manifests and enable config. The catalog, registry, normalization, and fail-fast
invariants are unchanged.

The provider module is separate from the agent-facing extension SDK. `meiva.extend`
and namespace registration operate above `base/lm` and load only in agent
processes, so they cannot supply bindings to gateway validation, labeler, or
eval consumers. `MEIVA_LLM_OVERRIDE` is likewise only a test-injection seam: it
replaces the factory and deliberately skips real-key validation rather than
adding a provider.

## Resolved questions

- **Dependencies:** provider dependencies are pinned in Meiva's `pyproject.toml`;
  there is no independent dependency-install mechanism.
- **Repository providers:** all nine current packages are static built-ins. Core
  ships the contract and the all-installed set, not fallback providers.
- **Tests:** `base/lm/providers/tests` locks the exact prefix set; contract tests
  lock duplicate/nested-prefix rejection, immediate model visibility,
  all 64 model/vendor mappings, archive/provider price equivalence, stop-vocabulary
  ownership, and gateway model views.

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
