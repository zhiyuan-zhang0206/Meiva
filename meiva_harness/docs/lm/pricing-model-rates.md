# Published Model Rates

`pricing_catalog_archive.json` holds these reviewed rates.

## Fast inference services

Fast service IDs have their own archive prices, even when their wire model
is shared with Standard. The following USD per million token rates were checked
2026-10-07 (2026-10-28 for `gpt-6.1-terra-fast`, 2026-11-18 for the GPT-6.2 rows,
2026-11-20 for `claude-fable-5-2-fast`, and 2026-12-12 for `gpt-6.3-astra-fast`)
against [OpenAI pricing](https://developers.openai.com/api/docs/pricing)
and [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing).
Triples are input / cache read / output. OpenAI's long-context rate prices the
whole request when input exceeds 272,000 tokens.

| Meiva service ID | Base rate | Long-context rate |
| --- | --- | --- |
| `gpt-6.3-astra-fast` | 16 / 0.80 / 80 | 32 / 1.60 / 120 |
| `gpt-6.2-astra-fast` | 16 / 0.80 / 80 | 32 / 1.60 / 120 |
| `gpt-6.2-sol-fast` | 4 / 0.20 / 20 | 8 / 0.40 / 30 |
| `gpt-6-astra-fast` | 20 / 2 / 100 | 40 / 4 / 150 |
| `gpt-6.1-sol-fast` | 4 / 0.20 / 20 | 8 / 0.40 / 30 |
| `gpt-6.1-terra-fast` | 2 / 0.10 / 10 | 4 / 0.20 / 15 |
| `gpt-6-sol-fast` | 4 / 0.40 / 20 | 8 / 0.80 / 30 |
| `gpt-6-luna-fast` | 0.20 / 0.02 / 1 | 0.40 / 0.04 / 1.50 |
| `gpt-5.6-sol-fast` | 8 / 0.80 / 40 | 16 / 1.60 / 60 |
| `gpt-5.6-terra-fast` | 4 / 0.40 / 24 | 8 / 0.80 / 36 |
| `gpt-5.6-luna-fast` | 0.40 / 0.04 / 2.40 | 0.80 / 0.08 / 3.60 |
| `claude-opus-5-fast` | 10 / 1 / 50 | Same |
| `claude-opus-5-5-fast` | 8 / 0.40 / 40 | Same |
| `claude-fable-5-2-fast` | 16 / 0.40 / 80 | Same |

The actual response service receipt controls billing. OpenAI may downgrade a
Fast request to Standard; missing or unknown Fast receipts fail rather than
guessing its price. Claude Opus 5 Fast remains subject to vendor access approval; Fable 5.2 and Opus 5.5 Fast need none (default Fast rate limit on the Start, Build and Scale tiers).
Anthropic serves Opus 5.6 Fast on Google Cloud only, not on the Claude API
([availability](https://platform.claude.com/docs/en/build-with-claude/fast-mode#feature-availability),
checked 2026-12-22), so there is no `claude-opus-5-6-fast` service and `claude-opus-5-5-fast` stays
in the spawn picker.
Anthropic cache writes are still outside Meiva's three-rate accounting model.

## Decision models

Decision models are priced on input only; output, and for OpenAI also cache reads and writes, are
not charged, so cache hit and miss carry the same rate. All hosted decision model ids have archive rows.

- **gemini-decision-2** costs $0.10 per 1M input tokens, output free ([Gemini Decisions API](https://blog.google/innovation-and-ai/technology/developers-tools/gemini-decisions-api/), checked 2026-12-16); **gemini-decision-1** also costs $0.10 per 1M input tokens, output free (checked 2026-11-12).

- **jev-1.13.0** costs $0.042 per 1M input tokens, output free ([TypeSafe models](https://docs.typesafe.ai/models), checked 2026-10-11). The id is a pinned release; the `jev-latest` alias is deliberately not used.
- **liquid-d1.2-ultra** (wire `d1.2-ultra`) costs $0.042 per 1M input tokens and **liquid-d1.2** (wire `d1.2`) costs $0.02 per 1M input tokens, output free ([Liquid d1 docs](https://docs.liquid.ai/lfm/models/d1), checked 2026-11-29). Both use pinned wire ids (`d1.3-ultra` is not yet live on `/decisions/v1/models`).
- **baseten-bison-1** (wire slug `decision-models/baseten-bison-latest` on `/v1/systemone`) costs $0.10 per 1M input tokens, output unbilled ([Baseten bison-1](https://www.baseten.co/library/bison-1/), checked 2026-11-29).
- **drex-max-v1.2** costs $0.03 per 1M input tokens, output unbilled ([Nace Drex pricing](https://console.nace.ai/docs/drex/reference/pricing), checked 2026-11-29). The id is a pinned release; `drex-latest` and the retired `drex-max` alias are deliberately not used.
- **gpt-6-luna-decisions** (wire model `gpt-6-luna` on `/v1/decisions`) costs $0.10 per 1M input tokens ([Decisions guide](https://developers.openai.com/api/docs/guides/decisions), checked 2026-10-11). The guide mentions long-context multipliers without a threshold; the model's input ceiling is held at the chat model's 272K base tier.

## Published model rates

- **gpt-5.6-sol carries its promotional price** ($4 in / $0.4 cached / $20 out per 1M, official model page checked 2026-09-06, valid at least through 2026-11-21). The revert to the standard rates ($5 / $0.5 / $30) is a deliberate manual flip in the archive, not an automatic period boundary.
- **claude-fable-5-2** costs $8 input / $0.20 cache read (0.025x) / $40 output per 1M tokens ($10 5m / $16 1h cache writes; [Anthropic pricing](https://www.anthropic.com/pricing), checked 2026-11-16). `claude-fable-5` and `claude-fable-5-1` remain spawnable and are display-superseded.
- **gemini-4-carbon and gemini-4-argon** share Google's launch rate of $2 input / $0.10 implicit cache read / $10 output per 1M tokens through 2026-11-30, rising to $4 / $0.20 / $20 from 2026-12-01 (activated at `2026-11-30T10:00:00Z`, UTC+14); **gemini-4-hydrogen** is flat at $1.50 / $0.075 / $7.50 per 1M tokens ([Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing), checked 2026-11-16); **gemini-4-neon** is flat at $3.00 / $0.15 / $15.00 per 1M tokens ([Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing), checked 2026-11-22).
- **gemini-helium** costs $1.50 input / $0.075 implicit cache read / $7.50 output per 1M tokens, the same as `gemini-4-hydrogen` ([Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing), checked 2026-12-22). `gemini-4-hydrogen` remains spawnable and is display-superseded; Google lists no shutdown for it ([changelog](https://ai.google.dev/gemini-api/docs/changelog), December 18).
- **claude-opus-5-6** and **claude-sonnet-5-6** keep their 5.5 predecessors' rates: $4 input / $0.20 cache read / $20 output ($5 5m / $8 1h cache writes) and $2 input / $0.10 cache read / $10 output ($2.50 5m / $4 1h cache writes) per 1M tokens ([Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing), checked 2026-12-22). `claude-opus-5-5` and `claude-sonnet-5-5` remain spawnable and are display-superseded.
- **claude-opus-5-5** costs $4 input / $0.20 cache read / $20 output per 1M tokens ([Anthropic pricing](https://www.anthropic.com/pricing), checked 2026-09-25). Cache writes cost $5 for 5m and $8 for 1h per 1M; Meiva bills the reported write TTL separately from ordinary input. `claude-opus-5` remains spawnable but is display-superseded by Opus 5.5.
- **claude-sonnet-5-5** costs $2 input / $0.10 cache read (0.05x) / $10 output per 1M tokens ([official model page](https://platform.claude.com/docs/en/models/sonnet-5-5/overview), checked 2026-11-20). Anthropic's [release notes](https://platform.claude.com/docs/en/release-notes/overview) date the cache-read cut from $0.20 to October 7, 2026 without a timezone, so the archive and plugin carry two periods that flip at `2026-10-07T12:00:00Z` (UTC-12, the latest global start of that date, so a decrease effective from the start of that date never under-reports spend; if it took effect only by the end of the date, up to about 24h of cache reads after the boundary are under-reported); earlier events keep $0.20. Cache writes cost $2.50 for 5m and $4 for 1h per 1M; Meiva bills the reported write TTL separately from ordinary input. `claude-sonnet-5` remains spawnable but is display-superseded.
- **gpt-6-sol** costs $2 input / $0.20 cached / $10 output per 1M for up to 272K input tokens, then $4 / $0.40 / $15 for the full request ([official model page](https://developers.openai.com/api/docs/models/gpt-6-sol), checked 2026-09-25). Cache writes cost $2.50 per 1M and are not modeled. `gpt-5.6-sol` and `gpt-6-sol` remain spawnable but are display-superseded by their next Sol model.
- **kimi-k3.1-pro** costs $2 input / $0.20 cached input / $10 output per 1M tokens ($2 5m / $4 1h cache writes), and **kimi-k3.1-pro-highspeed** $4 / $0.20 / $20 ($4 5m / $8 1h cache writes; [Moonshot pricing](https://platform.moonshot.ai/docs/pricing), checked 2026-10-24). Both carry the 1,048,576-token K3-series context window; Highspeed is the same model served 2-3x faster, and its cached input stays at the standard price. `kimi-k3` remains spawnable at $3 / $0.30 / $15 ($3 5m / $6 1h cache writes) but is display-superseded by K3.1 Pro, the post-trained successor ([kimi-k3.1-pro blog](https://www.kimi.ai/blog/kimi-k3-1-pro), checked 2026-10-24). Moonshot Chat Completions reports automatic 5m cache writes in `usage.prompt_tokens_details.cache_write_tokens`, which maps to `cache_write_5m`.
- **gpt-6.2-sol** costs $2 input / $0.10 cached / $10 output per 1M for up to 272K input tokens, then $4 / $0.20 / $15 for the full request, and **gpt-6.2-astra** $8 / $0.40 / $40, then $16 / $0.80 / $60 ([gpt-6.2-sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) and [gpt-6.2-astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra) model pages and [OpenAI pricing](https://developers.openai.com/api/docs/pricing), checked 2026-11-18). Both accept `low` through `max` and reject `none` and `minimal` (live-checked 2026-11-18). Cache writes cost $2.50 and $10 per 1M (30m) and are not modeled; Fast service bills 2x these rates. Ultrafast (3x Standard through 2027-02-28, 6x from 2027-03-01 Pacific) and the discounted background completion windows (30% / 40% below Standard) have no Meiva service id. `gpt-6.1-sol` and `gpt-6-astra` remain spawnable at their own published rates but are display-superseded by the GPT-6.2 tier of the same name, which OpenAI's [models page](https://developers.openai.com/api/docs/models) now features in their place.
- **gpt-6.3-astra** shares GPT-6.2 Astra’s Standard and Fast rates, including the 272K input boundary. Standard 30-minute cache writes cost $10 per million tokens, or $20 above 272K input tokens. Fast doubles these rates. OpenAI also offers Batch at half Standard rates and 12-hour cache writes for twice the 30-minute rate. GPT-6.3 Astra supports Fast. GPT-6.2 Astra also supports Ultrafast. [Model page](https://developers.openai.com/api/docs/models/gpt-6.3-astra), [OpenAI pricing](https://developers.openai.com/api/docs/pricing) (checked 2026-12-12).
- **gpt-6.1-sol** costs $2 input / $0.10 cached / $10 output per 1M for up to 272K input tokens, then $4 / $0.20 / $15 for the full request ([official model page](https://developers.openai.com/api/docs/models/gpt-6.1-sol), checked 2026-09-30). Cache writes cost $2.50 per 1M and are not modeled.
- **gpt-6.1-terra** costs $1 input / $0.05 cached / $5 output per 1M for up to 272K input tokens, then $2 / $0.10 / $7.5 for the full request ([official model page](https://developers.openai.com/api/docs/models/gpt-6.1-terra), checked 2026-10-28). It accepts the whole GPT effort ladder including `none`, unlike GPT-6.1 Sol. Cache writes cost $1.25 per 1M and are not modeled; Fast service bills 2x these rates. `gpt-5.6-terra` remains spawnable at $2 / $0.20 / $12 but is display-superseded by GPT-6.1 Terra, the same-series successor the [GPT-6 guide](https://developers.openai.com/api/docs/guides/latest-model#gpt-61-terra) migrates from it.
- **gpt-6-luna** costs $0.10 input / $0.01 cached / $0.50 output per 1M for up to 272K input tokens, then $0.20 / $0.02 / $0.75 for the full request ([official model page](https://developers.openai.com/api/docs/models/gpt-6-luna), checked 2026-09-25). Cache writes cost $0.125 per 1M and are not modeled. `gpt-5.6-luna` remains spawnable and is display-superseded.
- **DeepSeek's 2026-09-10 V4.1-Flash release cut Flash prices to `$0.003/$0.006` cache hit, `$0.15/$0.30` cache miss, `$0.60/$1.20` output (off-peak/peak)** from 2026-09-09T16:00:00Z — the Beijing-midnight boundary of the Change Log date it publishes in place of an instant. The retired `deepseek-v4-flash` and `deepseek-v4-flash-vision-exp` ids are absent from the registry and keep billing at the Flash price the page's footnote still states; their history stays archived. `deepseek-v4-pro` was never retired: DeepSeek announced the retirement on 2026-09-11 and withdrew it the same day ("In response to user demand, we have decided to continue providing API services for DeepSeek V4 Pro … with the billing method remaining unchanged"; the 2026-09-10 Change Log says the same), and the page charged `$0.022/$0.044` cache hit, `$0.66/$1.32` cache miss and `$1.98/$3.96` output (off-peak/peak) throughout. The Flash-priced band the archive carried from 2026-09-14T04:00:00Z was never true; removed 2026-10-29. The id stays out of the model registry (`lm_deepseek` declares `deepseek-flash` only), so a config naming it fails spawn validation. The page scopes peak hours Monday-Friday; archive windows recur daily, so weekends bill at peak rates, a known overestimate.
- **Xiaomi's MiMo V2.6 launch prices** are `$0.435/$0.0036/$0.87` for `mimo-v2.6-pro` and `$4.35/$0.036/$8.70` for `mimo-v2.6-pro-ultraspeed` (cache miss/cache hit/output USD per 1M; [official pricing](https://mimo.mi.com/docs/price/pay-as-you-go), checked 2026-09-22). `mimo-v2.5-pro` was deleted on 2026-10-21 when Xiaomi stopped serving it: the roster dropped it and a chat probe answered `400 Unsupported model` while V2.6 Pro answered 200. Its historical rates stay in the archive, and a config naming it fails spawn validation as unknown; the same holds for the earlier-removed `mimo-v2.5-pro-ultraspeed` id.
