# meiva.web — Web Access

## What it is

`meiva.web` provides web search and concurrent content fetching. Search results come from a search engine — Brave or DeepSeek, chosen by configuration — and content fetching pairs a page reader (Jina Reader or the DeepSeek Fetch tool) with LLM reading comprehension rather than raw HTML.

## Providers

`search()` and `fetch()` each run on one of two interchangeable providers, chosen by the `wiring.py` constants `SEARCH_PROVIDER` (`brave`, or `deepseek`) and `FETCH_READER` (`jina`, or `deepseek`). Both DeepSeek tools reuse `DEEPSEEK_API_KEY`. See [meiva.web providers](providers.md) for what changes for the caller, the rate contract that keeps a batch under DeepSeek's 5 QPS, and the two provider contracts.

## Core API

- `search(queries, count=10, max_concurrent=12) → list[list[SearchResult]]` — Concurrently search multiple queries. `queries` is a list of strings; `count` max results per query (limit 20). Results returned in input order.
- `fetch(targets, max_chars=50000, effort="none", max_concurrent=12) → list[str]` — Concurrently fetch multiple web pages and answer a `prompt` for each. `targets` is a list of `(url, prompt)` tuples; results returned in input order. An `effort` the fetch model does not have becomes the nearest level it has, and the answer ends with a line saying so. A target that fails leaves the others alone: its place holds `[failed] <reason>`, and `FetchError` is raised only when every target failed. `meiva.understand` follows the same rules through the same code (`meiva_harness/sdk/targets.py`).

Both are batch-only. By default each batch has a 12-item ceiling; pass a positive `max_concurrent=N` to choose another in-flight limit. The shared DeepSeek cap queues excess provider calls, and a terminal typed provider failure of a search query propagates as `SearchError`.

Unknown model-invocation errors in `fetch()` are not retried: a lone target raises the original
exception, and in a batch the target's place names only the type of the error. Error wording alone
never grants provider retry authority. Reader failures and empty model answers still raise `FetchError`.

## Data Types
- `SearchResult`: title, url, snippet, kind (`kind` is the source partition: web / news / videos / discussions)

## Key Dependencies
- **Does not depend on browser service**: `search` uses Brave Search API (`BRAVE_SEARCH_ENDPOINT`, `https://api.search.brave.com/res/v1/web/search`) or the DeepSeek Search tool; `fetch` uses Jina Reader (`JINA_READER_BASE`, `https://r.jina.ai/`, server-side headless fetching) or the DeepSeek Fetch tool. On the Jina path a hard login wall raises `FetchError`; DeepSeek reports the same situation as HTTP 403/404.

## Notes
`fetch()` returns LLM-refined answers. For events/versions/releases after training cutoff, verify with `search` + `fetch`—do not rely on time-sensitive information in training data.

## Structure
`meiva/web/__init__.py` is the namespace module: `search` and `fetch` validate through `plans.py` (no ambient reads) and each builds only its own operation's deps in `wiring.py` - `search_deps()` takes the search-provider constants and the provider keys from the SDK installation's credentials-backed `ProviderKeys`; `fetch_deps()` takes the reader and fetch-model constants, the same keys, the model catalog and the model overrides - then the batch runs in `runner.py`. The deps are plain values (`deps.py`, `configs.py`): no field is a callable; the two provider choices are enums (`SearchProvider`, `ReaderProvider`) that `wiring.py` builds from the constant text with `search_provider` / `reader_provider` (any other text is a `ValueError`) and that `runner.py` and `reader.py` dispatch on with an exhaustive `match`; the model call goes to the real provider factory, and the network is the real network at those endpoints.

What each provider is sent and how its answer is read are strict functions over those values: `wire.py` (Brave, Jina, the model call that answers a prompt), `deepseek_wire.py` and `failures.py`. `transport.py` is the one shell that sends a request through the shared retry policy and paces DeepSeek request starts; `brave.py`, `deepseek.py` and `reader.py` join the pure request and the transport. A non-model SDK installation therefore searches without a model catalog, while fetch still refuses one before any request. Tests build the deps from a configuration authority, point the endpoints at a listener on port 0 and script the answer model through `llm_override`; the pure side is asserted on values. The implementation modules load at the first call, not at `import meiva`.
