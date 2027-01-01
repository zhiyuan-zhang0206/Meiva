# Built-in model providers

The provider packages under `meiva_harness/lm/providers/` are listed by the static registry
(`registry.py`); the contract and mechanics are in
[model providers](../../docs/lm/model-providers.md) and
[provider mechanics](../../docs/lm/provider-mechanics.md).

## DeepSeek

The DeepSeek provider (`meiva_harness/lm/providers/deepseek/provider.py`) talks to DeepSeek's Anthropic-compatible endpoint via `DeepSeekChatModel`, takes `DEEPSEEK_API_KEY` from the `ProviderKeys` its composition root supplies (the host credentials file, or the SDK installation), maps graded reasoning effort onto `output_config.effort` via `extra_body` and `none` onto `thinking={"type": "disabled"}`, and declares native image attachment support (`media_types=frozenset({"image"})`, 32 MiB inline limit, 8192 px up to 14 images / 4096 px from 15 images) on `deepseek-flash` while keeping the prefix fallback `vision=False`.

`deepseek-flash` (DeepSeek V4.1-Flash) accepts Anthropic-format `image` blocks
on `/anthropic` (`document` blocks are unsupported, so PDF remains out), pins a
150s stream TTFT timeout to bound queue stalls, and uses 0.374 / 0.512
compaction thresholds on its 1M context window.

## Grok

Grok uses the Responses API for stateless replay of encrypted reasoning across tool
turns. The resident harness derives cache affinity from the conversation so
it can reuse the same route after a restart.
Grok 5 Beta requires a credential from an enterprise team with beta access.
See the [Grok 4.7 guide](https://docs.grok.com/developers/grok-4-7) and the
[Grok 5 Beta model card](https://docs.grok.com/developers/models/grok-5-beta).

## Gemini media

On a `meiva.understand` media call a Gemini model answers, `media_resolution` maps `low`/`medium`/`high` onto `google.genai.types.MediaResolution` (imported lazily inside the provider branch) and `media_thinking_level` takes precedence over the agent's `reasoning_effort` while leaving `include_thoughts=None` so thought blocks are not requested. On the agent main path, `include_thoughts=True` surfaces canonical `{"type": "thinking", "thinking": ...}` blocks unless thinking is disabled. `gemini-3.8-flash`, `gemini-3.1-pro-preview`, `gemini-4-argon`, `gemini-4-carbon`, `gemini-4-hydrogen`, and `gemini-4-neon` declare `effort_levels=("low", "medium", "high")` because `minimal` returns HTTP 400 on those models; `gemini-3.1-pro-preview` additionally pins `llm_retry_max_attempts=10` (preview rate limits) and `llm_stream_ttft_timeout_seconds=90.0` (Gemini streams no protocol preamble before the first thought/content chunk); `gemini-4-argon` pins the same 90s TTFT because google-genai retries a 429/503 internally for ~31s without emitting a byte, so the 30s shared floor kills a throttled-but-healthy request. `gemini-flash-lite-latest` tracks Google's stable Flash-Lite alias (`gemini-3.5-flash-lite`, defaulting to `minimal`).
