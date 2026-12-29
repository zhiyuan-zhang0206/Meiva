# Refresh Claude subscription balances on demand

Claude Code's SDK rate-limit events give precise quota values during ordinary
turns. An idle Host can go through a quota reset without receiving an event.
Use the CLI's headless `/usage` command to fill that gap on a balance read or
manual refresh. The command can return subscription status without a model turn.
Recent SDK observations satisfy the same freshness check as CLI readings.

Accept only a successful zero-turn report. Store the all-model session and
weekly percentages that Claude displays, and resolve its human-readable reset
times in the reported timezone. A reading may contain only the weekly window.
Keep the prior reading when the provider returns an unusable report for the
same account.

The CLI can contact the provider when its own cache is stale. Reuse the
per-account singleflight, thirty-minute freshness window, one-minute manual
cooldown, and five-minute provider cooldown. Propagate provider failures as
rate limits to stop retries across Hosts sharing the login.

[Host-local subscription balances](../../../mmhr/agent_host/invocation/docs/subscription-balances.md)
