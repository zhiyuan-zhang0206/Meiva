# Provider Mechanics

`provider_api.py` is the shared provider contract. A composition root calls
`meiva_harness.lm.providers.registry.build_model_catalog(home=...)` and retains the immutable
result in its Installation, application state or runtime owner. Every reader
receives that catalog, or its specific models, bindings, stops or prices view,
explicitly. Construction imports each built-in package's `provider.py` listed in
`meiva_harness/lm/providers/registry.py`. Each attempt uses a fresh builder; any
registration failure rejects the entire attempt, and a retry builds a new catalog.

A vendor SDK imported at `provider.py` top level is paid at every process start, because
catalog construction imports every built-in provider; keep it inside the function that uses it.

## Declaration and installation

- A provider's `provider.py` registers nothing: it exposes module-level
  `PROVIDERS: tuple[ProviderContribution, ...]`, each `ProviderContribution(binding, models)`.
  The registry (`meiva_harness/lm/providers/registry.py`) installs them into a
  `CatalogBuilder` (`meiva_harness/lm/catalog/__init__.py`).
  The prefix map is flat: duplicate or nested prefixes fail at load time, and a
  model id must begin with its binding prefix. Every model must have a price in
  `base/lm/pricing/pricing_catalog_archive.json`.
- `ModelSpec` entries collect in the builder and receive the same facts/price/effort
  validation. Record a knowledge cutoff when the provider publishes it. The prompt
  omits the cutoff when it is unknown. `build()` freezes them into an immutable `ModelCatalog` whose derived
  views (`supported_models`, `context_windows`, `knowledge_cutoffs`, `identities`) are
  computed from it. Independently constructed catalogs do not change each other.
  `concurrency`'s known-key set is derived from the supplied catalog's bindings.
- `CatalogBuilder` takes one `PriceBook` over the archive, and each call receives it from its
  owner. The provider that owns a client class registers its terminal-reason
  `StopSpec`; compatible bindings share that emitted `model_provider` key.
- A binding's optional `AttachPolicy` owns provider-specific per-media byte
  limits, image-dimension tiers, and native PDF document blocks. An absent
  policy preserves the core attachment defaults.

## Decision providers

`CatalogBuilder(prices, decisions)` takes the finished `DecisionCatalog` and keeps it apart from
the chat tables. A chat prefix that overlaps a decision prefix fails at load unless both belong to
one vendor (equal `display_name`). `ModelCatalog.key_envs` includes the decision providers' keys,
so bootstrap relays them like a chat binding's. Mechanics and call contract:
[Decision Models](../../../base/lm/decision/docs/decision-models.md).

## Builder and key contract

Fast inference services are independent selectable Meiva IDs. A provider may use
`with_fast_variants(PROVIDER, (standard_id, ...))` in `PROVIDERS`:
it derives `<standard_id>-fast` rows with `ModelSpec.fast_of`, inheriting model
facts and tuning while keeping separate archive prices and Fast supersession links.
The builder maps `fast_of` to the provider's wire model and Fast parameter.
Native vendor IDs such as MiMo UltraSpeed need no alias.

Bindings offering Fast variants must supply `served_speed(metadata)`. It
validates the actual response receipt as `InferenceSpeed`; missing or unknown
receipts give None, and the call is booked unpriced. An explicit Standard receipt selects the base
ID's rates. OpenAI Standard IDs explicitly send `service_tier="default"`, so
project-level Fast defaults cannot silently change their pricing.
The existing model API and picker derive both IDs and their prices from the
catalog; effort remains a separate setting.

- `build(ctx)` is a pure function of `BuildContext` (model, spec, thinking,
  resolved_effort, thinking_budget_tokens, disable_streaming, timeout, provider_model_ids,
  prompt_cache_key): no caller, agent, error history, or model routing is exposed. The builder validates `resolved_effort` with
  `validate_effort`; `ctx.keys.require(key_env)` fails at build time if the
  process's `ProviderKeys` lacks the key.
- A process holds its keys as one frozen `ProviderKeys` value
  (`base/lm/provider_keys.py`). The host supplies this value from the
  [credentials file](../../../base/host/env/credentials.py). SDK consumers resolve the file
  under the host home when they first need keys. The
  [process table](../../../base/host/env/processes.py) supplies the home as a launch fact. `build_chat_model`,
  model-list and context
  endpoints, vision checks and the compact gate's `resolve_context_budget`
  consume the supplied catalog without constructing an owner. DTO validators
  check overlay structure; admission checks membership with the request owner's
  model view before writes or execution.

## Unregistered model ids

A bound prefix in the low-level factory can dispatch an unregistered model id
with `BuildContext.spec = None`; the builder decides whether to accept it.
Admission and model selection separately enforce catalog membership.

Known declaration violations raise their typed registration error. Unexpected
Python errors from installation or final construction propagate with their
original object and traceback; no partial catalog is published.

Regression assertions: [test contracts](../../../meiva_harness/lm/tests/packages/lm/docs/contracts.md#provider-key-channel).

## Configured declarations

`decision_providers(home=...)` of `base/lm/decision/providers/typesafe` is the one provider declaration with an
input that is not source code: the user's local SystemOne registrations. It
reads `<home>/configs/lm_typesafe/config.json` (`typesafe/config_image.py`,
validated by `LocalDecisionConfig`; an absent image means no local service, an
invalid one raises) from the exact `build_model_catalog(home=...)` home. The result
is frozen into the local provider's binding and model/price rows, which must not
reread the process environment, Settings or mutable caller config during
inference. A later catalog build may observe a changed image; previous catalogs
retain their own snapshot. Each process reads its own image.
