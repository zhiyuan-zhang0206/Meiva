# meiva.web — Web Access

## What it is

`meiva.web` provides web search and concurrent content fetching. Search results come from a search engine — Brave or DeepSeek, chosen by configuration — and content fetching pairs a page reader (Jina Reader or the DeepSeek Fetch tool) with LLM reading comprehension rather than raw HTML.

## Providers

`search()` and `fetch()` each run on one of two interchangeable providers, chosen by the [provider constants](providers.md#choosing) `SEARCH_PROVIDER` (`brave`, or `deepseek`) and `FETCH_READER` (`jina`, or `deepseek`). Both DeepSeek tools reuse `DEEPSEEK_API_KEY`. See [meiva.web providers](providers.md) for what changes for the caller, the rate contract that keeps a batch under DeepSeek's 5 QPS, and the two provider contracts.

## Core API

- `search(queries, count=10, max_concurrent=12) → list[list[SearchResult]]` — Concurrently search multiple queries. `queries` is a list of strings; `count` max results per query (limit 20). Results returned in input order.
- `fetch(targets, max_chars=50000, effort="none", max_concurrent=12) → list[str]` — Concurrently fetch multiple web pages and answer a `prompt` for each. `targets` is a list of `(url, prompt)` tuples; results returned in input order. An `effort` the fetch model does not have becomes the nearest level it has, and the answer ends with a line saying so. A target that fails leaves the others alone: its place holds `[failed] <reason>`, and `FetchError` is raised only when every target failed. `meiva.understand` follows the same rules through the same code ([ordered target batches](../../../base/batching/targets.py)).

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

## Execution boundary

Search runs synchronously in the SDK process with the credentials and clock
that process already holds. It can run without a model catalog. Fetch sends
one [ARP request](../../../base/api_contracts/harness/model/operations.py) to the
Meiva Harness, which reads each page and answers its prompt. Both sides use the
same [HTTP transport and provider wire code](../../../base/lm/web/) so retry,
pacing, and error handling stay consistent.
