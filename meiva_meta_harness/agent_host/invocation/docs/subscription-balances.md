# Host-local subscription balances

Each Host collects subscription windows for its local logins. Codex and
Antigravity have one background collector each. Claude Code contributes
observations from ordinary local Agent turns, and a background login check
keeps its stored reading tied to the current login.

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
  `refreshToken: false`. The collector keys the account by its ChatGPT user
  ID. Older CLIs omit that ID, so the collector reads the `chatgpt_user_id`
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
  unparseable, the collector fails closed to the configured alias or a
  Host-specific key. Once a Host's own `id-*` sample reaches the 30-minute
  freshness limit, it probes again instead of deferring indefinitely so a local
  account switch on a non-preferred Host is still detected.
- **Claude Code** records five-hour and all-model weekly windows reported by
  the official SDK during ordinary turns on any active local Claude Code Agent.
  If the SDK's existing initialization response supplies an account email,
  the adapter uses it to derive the key. A newly initialized SDK session can
  report a changed login. A merged reading keeps the older observation time.
  About every five minutes the collector also runs `claude auth status --json`.
  A confirmed sign-out discards the stored Claude reading; a signed-in login
  that reports an email discards readings stored under any other account key,
  including a configured alias. An unknown login state changes nothing.

Meiva derives account keys before persisting or sharing a reading. The
collectors use the official CLI and SDK and leave login credentials in those
clients' ownership; the Codex collector only reads identity claims from the
stored login.

A collector skips usage requests when a compatible sample is less than five
minutes old and its expiry and known reset times are still in the future. When a
reachable peer supplies that sample for the same account, the collector
checks again after one minute. Other scheduled refreshes run about every five
minutes. A failed usage request retains the same account's previous reading.
A provider error that may hide upstream rate limiting cools down that
provider for five minutes. A local transport or storage failure can retry
after one minute.

## Storage and reads

`host.db.subscription_balances` holds the latest local reading for each
provider. A confirmed account change discards the previous account's sample
(before requesting quota for Codex, and before storing the new sample for
Antigravity). Samples have a 30-minute expiry and retain the provider's reset
times.

The browser snapshot pulls cached readings from enrolled Hosts under a
shared 4-second deadline. The ingress merges exact provider/account keys
and reports unavailable Hosts separately. Browser and peer reads never
launch a provider probe or wake a collector.
