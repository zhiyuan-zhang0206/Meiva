# Host-local subscription balances

The Agent Host shows Codex, Claude Code and Antigravity subscription windows from
its own readings. `LocalSubscriptionBalances`
(`host_runtime/peer/subscription_balances.py`) collects them; no external
collector or statistics database is involved.

## Configuration

`host.json` may assign subscription accounts to the host. Use a stable, opaque
account ID for each provider account across the cluster. Accounts are unique per
`(provider, account)`, at most 16.

```json
{
  "subscription_balances": [
    {"provider": "codex", "account": "subscription-a"},
    {"provider": "claude", "account": "subscription-b"},
    {"provider": "antigravity", "account": "subscription-c"}
  ]
}
```

With no account configured for a provider whose executable is set in
`host.json`, the host reports a single account named after the provider.

A host with more than one Claude account names the local active Claude Code
Agent whose turns supply a configured Claude balance:

```json
{
  "claude_balance_source": {
    "account": "subscription-b",
    "agent": "019b0f47-8303-7643-b4ec-a802df9f0edc"
  }
}
```

The account must be listed in `subscription_balances`, and the Agent must be an
active local Claude Code Agent; config validation refuses anything else.

## Collection

- **Codex**: when `codex` is set, the host starts `codex app-server` over stdio
  against the default Codex home and sends only initialization and
  `account/rateLimits/read`. It does nothing without that home's `auth.json`.
- **Antigravity**: when `antigravity` is set, the host runs
  `agy -p /usage --output-format json --mode plan` and keeps the subscription
  groups with percentages and known windows.
- **Claude Code**: the host records the five-hour and all-model weekly windows
  that the official SDK reports during ordinary turns on the source Agent. A
  value appears only after the first such event. A merged reading keeps the
  older window's observation time.

Codex and Antigravity refresh about every five minutes, retry a failure after a
60-second cooldown, and skip an account whose reading is still recent. Each
reading is fresh for 30 minutes. A failed probe keeps the previous reading.

## Storage

Each reading is written to the host's private
`subscription-balances/<provider>-<account>.json` and to the `host.db`
`subscription_balances` table. On startup the host seeds `host.db` from that
directory. Reading balances never launches a CLI, starts a login or refreshes
provider credentials; an unconfigured source or missing reading stays
unavailable.

## Quota fallback

Fallback uses the same host-local readings and scoped provider faults. All
Agents whose harness runs against the exhausted local account stop admitting
input on it. A running turn reaches its terminal boundary first. The Host uses
the Agent's ordered runtime override to select the next eligible harness and
records the account and reset in the timeline.

- **Claude Code** reports a rejected SDK rate-limit observation on the turn
  and an unsuccessful result, an HTTP 429/rate-limit result, or its declared
  `You've hit your limit` error.
- **Codex** reports a terminal app-server error or failed turn with
  `codexErrorInfo` of `usageLimitExceeded` or `rateLimitExceeded`. The older
  exact `usage limit reached` failure is also recognized.
- **Antigravity** reports an ACP prompt error beginning with
  `Individual quota reached.` The Host uses the relative reset when the error
  reports it in hours, minutes and seconds.

Explicit faults and exhausted windows stay effective through their observed
reset. When the provider supplies no reset, a later fresh available reading
clears the fault. Fault receipts live beside the balance receipts in the private
Host home. The Host can attribute one configured account per provider home, or
use the designated Claude source to identify that home's account. An ambiguous
provider home stays unbound and the Host reports the fault on the Agent that
received it.

At 90% used, the Host queues one system note per Agent and identified quota
window. Its durable inbox key includes the provider, account, window and reset.
The note names the next available fallback and explains how a Host SDK caller
can leave a catch-up letter and switch at turn end. The Host writes fallback
settings in the existing runtime override. See
[Subscription quota fallback](../../../../../base/agents/docs/harness/harness.md#subscription-quota-fallback).
