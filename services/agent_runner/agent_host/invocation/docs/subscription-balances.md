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

Fallback uses fresh host-local readings and scoped provider faults. Agents with
a fallback list hold new input on an exhausted account and consider the next
eligible harness at the turn boundary. Agents without a list keep their normal
admission policy.

- **Claude Code** requires a same-turn rejected SDK observation for the shared
  five-hour or all-model weekly window and an unsuccessful result. Generic HTTP
  429, per-minute throttles, model-specific windows and server errors do not
  establish account exhaustion.
- **Codex** uses a failed turn with `codexErrorInfo: usageLimitExceeded`. The
  older exact `usage limit reached` failure is also recognized.
- **Antigravity** reports an ACP prompt error beginning with
  `Individual quota reached.`. The Host uses the relative reset when present.
  A reading establishes account exhaustion only when both model groups have
  an exhausted window.

Explicit faults stay effective through their observed reset. When the provider
supplies no reset, a later fresh available reading clears the fault. Fault
receipts live beside the balance receipts in the private Host home. The Host
uses one configured account per provider home, or the designated Claude
source. If the account is ambiguous, the fault stays on the failed turn.

When a fresh reading reaches 90% used, the Host records a system note for
Agents with a claimed or running turn. An Agent that starts a turn later in the
same window gets the note with that turn's input. The Host records at most one
note per Agent and window, keyed by provider, account, window and reset. The
Host drops expired warnings. Agents with no turn in the window receive no
note. A warning never starts a turn. See
[Subscription quota fallback](../../../../../base/agents/docs/harness/harness.md#subscription-quota-fallback).
