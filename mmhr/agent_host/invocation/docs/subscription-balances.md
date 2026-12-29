# Host-local subscription balances

Each Host collects subscription windows for its local logins, when a page asks
for them. Claude Code also contributes observations from ordinary local Agent
turns. There is no background collector: a Host that nobody reads probes
nothing.

## Configuration

A Host uses one login per provider. When the official client supplies account
identity, that identity determines the subscription's opaque account key.
Otherwise, `host.json` can declare a logical alias for the login.

```json
{
  "subscription_account_aliases": {
    "antigravity": "subscription-a"
  }
}
```

Set the same alias on Hosts that actually share that provider's login.
Aliases contain lowercase letters, digits, underscores and hyphens. The
prefixes `id-` and `host-` are reserved. Without a provider identity or alias,
a subscription is shown under a Host-specific key. Update the alias when
switching a login whose official client cannot identify the account.

## Collection

- **Codex** starts `codex app-server` over stdio and sends `account/read` with
  `refreshToken: false`. The probe keys the account by its ChatGPT user
  ID. Older CLIs omit that ID, so it reads the `chatgpt_user_id`
  and `email` claims of the stored login's `id_token` in `~/.codex/auth.json`
  (the probe runs without `CODEX_HOME`) and uses that ID only when the email
  matches the one `account/read` reports; this gives mixed CLI versions one
  account key. Without a matching stored login it falls back to the
  normalized account email. No token is kept or logged. It then requests
  `account/rateLimits/read` when a sample is needed. Sign-out and other
  authentication modes clear the prior subscription reading.
- **Antigravity** runs `agy -p /usage --output-format json --mode plan --log-file <private-log>`
  using a `0600` log file inside the Host's private run directory and records
  the subscription windows for its model groups. It reads the active account
  email emitted by `agy`'s own `applyAuthResult` log line (covering legacy
  keyring, unified keyring, and file-backed auth without reading OAuth tokens),
  normalizes and hashes it via `subscription_account_key(..., kind="email")`,
  and deletes the log immediately. That live identity overrides any static
  `subscription_account_aliases` entry; when the log line is absent or
  unparseable, the probe fails closed to the configured alias or a
  Host-specific key.
- **Claude Code** records five-hour and all-model weekly windows from
  `rate_limit_event` in ordinary local Agent turns. The SDK initialization can
  identify the account and signal a changed login. A reading that combines two
  observations keeps the older observation time.
  When a Host needs to refresh, it confirms the login with
  `claude auth status --json` and runs `claude -p /usage --output-format json`
  for the signed-in account. The probe leaves the CLI's stored login available
  and disables session persistence, tools, MCP servers, and settings sources.
  Its 15-second timeout bounds a stalled CLI while allowing it to fetch the
  provider's quota. Only a successful zero-turn result is accepted. It may omit
  the five-hour window while that window is inactive. Model-specific limits
  and the usage breakdown are ignored. Reset times are converted from the
  CLI's timezone to UTC when they can be parsed.
  An unknown login state or missing email retains the prior reading and cools
  down for five minutes. A confirmed sign-out discards the Claude reading. A
  confirmed email change discards readings for other accounts, including
  configured aliases, before probing for usage.

Meiva derives account keys before persisting or sharing a reading. The probes
use the official CLI and SDK and leave login credentials in those clients'
ownership; the Codex probe only reads identity claims from the stored login.

## Reading

A browser snapshot returns the stored readings at once and then, in the
background, refreshes each account whose reading is thirty minutes old or
missing (and whose account-level cooldown has expired). For Codex, when the
stored login identity in `~/.codex/auth.json` matches a recent local reading,
the Host short-circuits before spawning `codex app-server`. A recent Claude
reading also short-circuits before either CLI command, and a confirmed
sign-out suppresses automatic checks for thirty minutes.
The ingress asks one Host logged into each account, chosen at random, and fails over to
the next one only when that Host cannot be reached or cannot serve the request;
an upstream provider error or active cooldown returns HTTP `429`, stops the
cascade immediately, and cools down that `(provider, account)` for five minutes.
A second request for the same account joins the probe in flight.

An explicit manual refresh (`POST /api/status/balances/refresh`) bypasses the
thirty-minute cache window so the user can request a fresh reading on demand,
while remaining guarded by singleflight, a one-minute minimum manual cooldown,
and any active five-minute upstream provider cooldown.

A Host answers a request with a reading younger than thirty minutes without
probing again. A failed usage request retains the same account's previous
reading. A provider error that may hide upstream rate limiting cools down that
provider for five minutes. A local transport or storage failure can retry after
one minute.

## Storage and reads

`host.db.subscription_balances` holds the latest local reading for each
provider. A confirmed account change discards the previous account's sample
(before requesting quota for Claude and Codex, and before storing the new
sample for Antigravity). Samples have a 30-minute expiry and retain the provider's reset
times.

The browser snapshot pulls cached readings from enrolled Hosts under a
shared 4-second deadline. The ingress merges exact provider/account keys
and reports unavailable Hosts separately. Reading another Host's stored
readings never launches a provider probe; only a refresh request does.
