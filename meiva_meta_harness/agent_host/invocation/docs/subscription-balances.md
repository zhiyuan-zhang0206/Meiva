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
- **Claude Code** records five-hour and all-model weekly windows reported by
  the official SDK during ordinary turns on any active local Claude Code Agent.
  If the SDK's existing initialization response supplies an account email,
  the adapter uses it to derive the key. A newly initialized SDK session can
  report a changed login. A merged reading keeps the older observation time.
  A requested reading runs `claude auth status --json`, at most once in thirty
  minutes, so that the stored reading stays tied to the current login.
  An unknown login state or missing email changes nothing and cools down for
  five minutes. A confirmed sign-out discards the stored Claude reading; a
  signed-in login that reports an email discards readings stored under any other
  account key, including a configured alias.

Meiva derives account keys before persisting or sharing a reading. The probes
use the official CLI and SDK and leave login credentials in those clients'
ownership; the Codex probe only reads identity claims from the stored login.

## Reading

A browser snapshot returns the stored readings at once and then, in the
background, refreshes each account whose reading is thirty minutes old or
missing (and whose account-level cooldown has expired). For Codex, when the
stored login identity in `~/.codex/auth.json` matches a recent local reading,
the Host short-circuits without spawning `codex app-server`. For Claude, which
has no balance endpoint, a successful login check is cached per account for
thirty minutes so idle periods never rotate checks across Hosts every minute.
It asks one Host logged into that account, chosen at random, and fails over to
the next one only when that Host cannot be reached or cannot serve the request;
an upstream provider error or active cooldown returns HTTP `429`, stops the
cascade immediately, and cools down that `(provider, account)` for five minutes.
A second request for the same account joins the probe in flight.

An explicit manual refresh (`POST /api/status/balances/refresh`) bypasses the
thirty-minute cache window so the user can request a fresh reading on demand,
while remaining guarded by singleflight, a one-minute minimum manual cooldown,
and any active five-minute upstream provider cooldown. For Claude, manual
refresh only re-checks login status when the cooldown allows.

A Host answers a request with a reading younger than thirty minutes without
probing again. A failed usage request retains the same account's previous
reading. A provider error that may hide upstream rate limiting cools down that
provider for five minutes. A local transport or storage failure can retry after
one minute.

## Storage and reads

`host.db.subscription_balances` holds the latest local reading for each
provider. A confirmed account change discards the previous account's sample
(before requesting quota for Codex, and before storing the new sample for
Antigravity). Samples have a 30-minute expiry and retain the provider's reset
times.

The browser snapshot pulls cached readings from enrolled Hosts under a
shared 4-second deadline. The ingress merges exact provider/account keys
and reports unavailable Hosts separately. Reading another Host's stored
readings never launches a provider probe; only a refresh request does.
