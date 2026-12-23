# Claude turns cache for one hour

## Context

Anthropic keeps a prompt-cache entry 5 minutes after its last use by default, or
one hour with `"ttl": "1h"`. Writing costs 1.25x the input price at 5 minutes and
2x at one hour; a read costs the same and restarts the timer. One hour therefore
pays only for gaps of 5 to 60 minutes: under 5 minutes the short entry is kept
alive for free, and past an hour both are gone
([Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching),
checked 2026-12-22).

An agent waits on people, peers and background work, and each miss rewrites its
whole context. A replay of Claude Code transcripts under both lifetimes, at each
model's own read price, shows that `1h` lowers input cost overall. The saving
sits in long sessions. Short, busy ones pay more, on a small bill.

## Decision

- An agent's turn model uses `claude_cache_ttl`, default `1h`.
- An agent can be pinned to `5m` through `config_overlay`, for a short worker that
  never waits.
- A model built anywhere else uses `5m`: it sends its prefix once, so a longer
  lifetime only doubles the write.

## Alternatives rejected

- **Keep `5m` and make `1h` opt-in.** The costly case is the long-lived agent, which
  nobody would remember to pin.
- **Choose per request from the last gap.** The next gap is what matters, and it is
  unknown when the entry is written.
- **Send keep-alive requests while idle.** Cheaper on models with very low read
  prices, but it needs a timer that outlives the turn's process.

## Consequences

The evidence is a simulation on another harness's traffic. Once native Claude agents
run on API billing, compare `cache_write_1h` and `cache_read` in
`host_llm_usage_ledger` and revisit the default if short agents dominate.
