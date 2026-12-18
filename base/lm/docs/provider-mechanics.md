# Provider Mechanics

`provider_api.py` is the shared provider contract. A composition root calls
`base.lm.providers.registry.build_model_catalog(home=...)` and retains the immutable
result in its Installation, application state or runtime owner. Every reader
receives that catalog, or its specific models, bindings, stops or prices view,
explicitly. Construction imports each built-in package's `provider.py` listed in
`base/lm/providers/registry.py`. Each attempt uses a fresh builder; any
registration failure rejects the entire attempt, and a retry builds a new catalog.

A vendor SDK imported at `provider.py` top level is paid at every process start, because
catalog construction imports every built-in provider; keep it inside the function that uses it.

## Declaration and installation

- A provider's `provider.py` registers nothing: it exposes module-level
  `PROVIDERS: tuple[ProviderContribution, ...]` (and `DECISION_PROVIDERS` where it
  has decision models), each `ProviderContribution(binding, models, pricing)`.
  The registry (`base/lm/providers/registry.py`) installs them into a
  `CatalogBuilder` (`base/lm/catalog/__init__.py`).
  The prefix map is flat: duplicate or nested prefixes fail at load time, and a
  model id must begin with its binding prefix. Prices must name a registered
  model; they must be finite, non-negative, HTTPS-provenanced, and carry a
  YYYY-MM-DD source-check date.
- `ModelSpec` entries collect in the builder and receive the same facts/price/effort
  validation; `build()` freezes them into an immutable `ModelCatalog` whose derived
  views (`supported_models`, `context_windows`, `knowledge_cutoffs`, `identities`) are
  computed from it. Independently constructed catalogs do not change each other.
  `concurrency`'s known-key set is derived from the supplied catalog's bindings.
- Provider rates are the runtime source for chat models. Registration removes an
  overlapping archive row from the in-memory catalog view; `rates_at` therefore
  selects provider rates for bound chat models and archive rates for catalog-only
  services. Each call receives the owner's `PriceBook`; its
  active view excludes retired-history entries. The provider that owns a client class registers its terminal-reason
  `StopSpec`; compatible bindings share that emitted `model_provider` key.
- A binding's optional `AttachPolicy` owns provider-specific per-media byte
  limits, image-dimension tiers, and native PDF document blocks. An absent
  policy preserves the core attachment defaults.

## Decision providers

A `provider.py` may also expose `DECISION_PROVIDERS`: decision
models are installed by `CatalogBuilder.install_decision` into parallel catalog tables, never
into the chat tables. Decision and chat prefixes share one namespace across providers, so a
collision in either direction fails at load; one provider may hold both under a vendor prefix.
Their `key_env` is relayed by bootstrap like a chat binding's. Mechanics and call contract:
[Decision Models](decision-models.md).

## Builder and key contract

Fast inference services are independent selectable Meiva IDs. A provider may use
`with_fast_variants(PROVIDER, {standard_id: PriceRates(...)})` in `PROVIDERS`:
it derives `<standard_id>-fast` rows with `ModelSpec.fast_of`, inheriting model
facts and tuning while keeping separate prices and Fast supersession links.
The builder maps `fast_of` to the provider's wire model and Fast parameter.
Native vendor IDs such as MiMo UltraSpeed need no alias.

Bindings offering Fast variants must supply `served_speed(metadata)`. It
validates the actual response receipt as `InferenceSpeed`; missing or unknown
receipts fail before accounting. An explicit Standard receipt selects the base
ID's rates. OpenAI Standard IDs explicitly send `service_tier="default"`, so
project-level Fast defaults cannot silently change their pricing.
The existing model API and picker derive both IDs and their prices from the
catalog; effort remains a separate setting. The pricing synchronizer parses
both literal rate tables without executing provider code.

- `build(ctx)` is a pure function of `BuildContext` (model, spec, thinking,
  resolved_effort, thinking_budget_tokens, disable_streaming, timeout, provider_model_ids): no caller, agent, error
  history, or routing is exposed. The builder validates `resolved_effort` with
  `validate_effort`; `ctx.keys.require(key_env)` fails at build time if the
  process's `ProviderKeys` lacks the key.
- A process holds its keys as one frozen `ProviderKeys` value
  (`base/lm/catalog/provider_keys.py`). Each composition root builds it with
  `process_provider_keys(catalog)` (`base/lm/factory.py`): the live
  environment first, then the local cluster `.env` only for declared keys the
  environment lacks, so an available key never depends on reading the fallback
  file. The gateway builds it at each use, so a key edited in `.env` is served
  without a restart; the agent host builds it once at boot and the SDK
  installation carries it. Split runners
  receive bindings' present keys through bootstrap secrets, and
  a single-box agent child receives only those declared keys from its parent's
  env. A Native agent hosted by an Agent Host that takes its model credential from the host gets
its provider's key from the host's `credentials/<key_env>` file
([credential files](../../../docs/decisions/runtime/hosts/2026-12-18-credential-files.md)); the
closed set of file names is `chat_provider_key_envs()` plus the Claude Code token. A provider key is deliberately not a Settings field. `build_chat_model`,
  `validate_model_launch`, model-list and context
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

Regression assertions: [test contracts](../../packages/tests/lm/docs/contracts.md#provider-key-channel).

## Configured declarations

`typesafe.decision_providers(home=...)` is the one provider declaration with an
input that is not source code: the operator's local SystemOne registrations. It
reads `<home>/configs/lm_typesafe/config.json` (`typesafe/config_image.py`,
validated by `LocalDecisionConfig`; an absent image means no local service, an
invalid one raises) from the exact `build_model_catalog(home=...)` home. The result
is frozen into the local provider's binding and model/price rows, which must not
reread the process environment, Settings or mutable caller config during
inference. A later catalog build may observe a changed image; previous catalogs
retain their own snapshot. The gateway's cluster bootstrap packet no longer
carries these fields: each process reads its own image.
