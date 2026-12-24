# LLM Billing Catalog

`base/lm/pricing/__init__.py` + `pricing_catalog_archive.json` — how one call becomes one dollar figure. The archive is the only place a price is written. `base.lm.pricing.archive.load_price_book` is the one lookup: the Meiva Harness catalog and the Host's accounting both quote from it (`parse_archive` is the pure parse).

## Selection

- Every model entry has official-source provenance (`source_url` + `source_checked_at`) plus gapless effective periods, input-token tiers, and optional recurring UTC rate windows. An entry stays after its model is retired from a provider, so price history survives.
- Providers declare models, never prices. Catalog construction rejects a spawnable chat model or a decision model the archive does not price. A key ending in `*` prices every id with that prefix; only the user-registered `local-decision-*` ids need one.
- Every entry declares a stable `vendor` alongside the bare model key. Billing events preserve that separation; see [`pricing_catalog_schema.md`](pricing_catalog_schema.md).
- `rates_at(model, at, input_tokens)` selects one exact 3-rate tuple `(cache_miss, cache_hit, out)` USD/M. `quote()` returns those rates and the computed cost atomically, so a scheduled boundary cannot split the event snapshot. What it cannot price it returns as `Unpriced(cause, detail)`; it does not raise on reported figures.
- Cache-hit and cache-miss input are priced separately on purpose — a 2-tuple that ignores cache hits can overestimate a cache-heavy batch many times over.
- Optional `cache_write_5m`, `cache_write_1h`, and `cache_write_30m` rates belong to each selected tier/window. Cache writes are subdivisions of total input, removed from ordinary input before pricing, never added as extra input. Anthropic declares 1.25x input for 5-minute writes and 2x for 1-hour writes, including Fast services ([official pricing](https://platform.claude.com/docs/en/about-claude/pricing), checked 2026-10-08). A reported write without its declared rate makes the call unpriced; `VENDOR_CACHE_WRITES` states which classes each vendor reports and a completeness test requires every priced chat model to declare exactly those ([Cache-write pricing](cache-writes.md)).
- `pricing/cache_writes.py` counts each write once: the TTL breakdown supersedes its aggregate. OpenAI defaults to 30 minutes; Anthropic defaults to 5 minutes. See [Cache-write pricing](cache-writes.md).
- Date-only future increases with no provider timezone use the documented conservative UTC+14 boundary and carry an `effective_time_note`; exact published instants are used unchanged.
- Cost is computed at usage time with the price in force then and recorded on the usage event as a snapshot, so a price change never rewrites history.

## Sourcing

- `scripts/model_registry/update_model_pricing.py` reconciles strict official-source adapters with the archive and proposes a reviewable change; it gates on the DeepSeek page's column markers and the footnote bodies they cite. Runtime pricing stays deterministic and network-free. Only DeepSeek has an adapter; every other vendor stays a reviewed catalog.
- Archive period boundaries must be ISO-8601 strings or null.
- **Never convert a vendor's CNY prices.** Alibaba publishes USD per model rather than converting at one rate: qwen3.8-max implies ~7.27 CNY/USD, qwen3.8-27b ~7.08. Deriving 27b at max's rate gives 0.4125/1.65/0.0825 against the published 0.424/1.696/0.085 — a ~3% error baked into every cost row. Read the model page's own USD column.
- **A tier boundary must be an exact token count**, and the parser validates gapless coverage. Alibaba's docs express Qwen boundaries only as `Input<=256k`, so a tiered Qwen cannot be registered off the docs website; an account's own `GET /api/v1/models` reports `"range_name": "Default"` (single flat tier) and is the authority on tiering. All three registered Qwen models are flat.
- **qwen3.8-flash uses the landed Model Studio EN page's Beijing USD column** (`$0.113 / $0.014 / $0.382`, checked 2026-09-02). The earlier QwenCloud figures tracked the Singapore column, overstated Beijing cost, and are retired (see the module docstring).
- Rates are **region-specific**, and Qwen's endpoint is the provider constant `DASHSCOPE_BASE_URL` in `meiva_harness/lm/providers/alibaba/provider.py`. The archive's Qwen entries are Beijing; Singapore prices the same models differently (qwen3.8-max $2.00/$0.25/$6.00 against Beijing's $1.65/$0.206/$4.951). Repointing the base URL at another region means re-checking the archive.

## Published model rates

Model-specific rates and caveats: [Published Model Rates](../../../../meiva_harness/docs/lm/pricing-model-rates.md).

## Notes

- **DeepSeek reasoning tokens** count into output and bill at the merged output rate; `usage_metadata` reports them separately but the underlying rate is the same.
- Providers reporting a cache hit through the OpenAI `prompt_tokens_details.cached_tokens` field reach `cache_read` with no per-vendor wiring — langchain-openai maps it, `reported_usage` sums it, `quote()` prices it.
- **Embeddings** are priced through the catalog like chat models, with `tok_out=0` and no cache-metering fields. All input is billed at the ordinary input rate. `image_input` records the image-embedding rate for future multimodal use; today's memory-search driver embeds text only.

- Key deps: [Language Model Provider Layer](../../../../meiva_harness/docs/lm/lm/lm.md) (the provider overview this split out of)
