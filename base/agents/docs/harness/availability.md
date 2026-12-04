# Harness Availability

## Local probe

`meiva harness status` reports one row per harness for this machine.
A row carries a status — `available` (installed, signed in, and live model options
read), `unavailable` (not installed, no sign-in, or credentials that cannot renew
and have expired) or `unknown` (installed, but sign-in or live model options could
not be read) — plus a readable reason, the executable a session would start,
whether PATH led to it, `models` (`ProbedHarnessModel` entries with per-model
reasoning-effort options and default), and `default_model`.

The probe asks about a stored sign-in; it does not authenticate. Two distinctions
follow. A store is evidence, an account record is not: `~/.claude.json` keeps
`oauthAccount` after the login behind it dies, so a probe reading it alone called
an ubuntu machine signed in while its CLI reported `loggedIn: false`; the record
now reads `unknown`. And a recorded expiry proves a logout only where the
credential cannot renew itself — Claude Code's refresh token does, its access
token is renewed from it, and Antigravity records a one-hour access token plus
the refresh token that replaces it. A past access-token expiry only schedules the
next renewal, so it is reported as age. Where the store records no expiry at all
(Codex keeps opaque tokens), the token is the evidence and the reason its age.

The store has to belong to the CLI: Antigravity's IDE writes
`~/.gemini/jetski-standalone-oauth-token`, the CLI reads only its own
`antigravity-cli/antigravity-oauth-token`, and an IDE-only machine answers
`authentication required` — so only the CLI's file is read.

The probe asks the CLI, then reads the store. It runs `claude auth status --json`,
`codex login status` or `agy models` — the one that belongs to that
harness — through the environment a session would be handed (preserving caller
`PATH`, `HOME`, and CLI auth/config directory variables alongside the install
directories) and under a bounded timeout, falling back to the stored credential
only when the CLI cannot answer: a timeout, a binary that will not run, or
output that names no login state. If `agy models` (whose answer is both the login evidence and the catalogue) or the
`codex` app-server session times out, it is retried once. Both go through
`retry_once_on_timeout` in `harness_model_probe.py` with a `ProbeTimeouts`
(`AGY_MODELS_TIMEOUTS` 18s then 8s, `CODEX_APP_SERVER_TIMEOUTS` 10s then 10s), so no
harness has a private retry budget; the local reads `claude auth status` and
`codex login status` have no retry bound and are tried once. The retry exists
because the home uplink drops a dial now and then (2026-12-04: three spawn
refusals in an afternoon from a codex probe that takes 4-7s and met a 5s proxy
dial timeout) and a second attempt on a fresh connection almost always lands.
Once sign-in is established, the probe queries
the CLI's live model and effort catalogue in parallel across external harnesses
(`agy` reuses its login stdout; `codex` also reads `account/read` and app-server
stderr to catch invalidated or already-used refresh tokens without rotating valid
ones and marks them `unavailable`); if the model catalogue cannot be read or
returns empty, the row degrades to `unknown` with the catalogue failure appended
to `reason`. Neither path starts a turn or spends model quota, and a sign-in or
model list nobody can prove stays `unknown` rather than an invented answer. A probed model the catalog has no price for is not
reported at probe time (the probe lists what a CLI offers, not what ran); a call the
catalog cannot price raises `llm_usage_unpriced`. When
PATH misses a user-level install the probe still looks in the conventional bin
directories, because an agent process starts without the interactive shell
profile; `on_path=false` says that is how the executable was found.

Recording and validating the harness is one slice: the launchers that actually
start a session on an external harness are separate, and they read this column
rather than re-deriving the choice.

## Choosing a harness for a new agent

The spawn form reads `GET /api/cluster/machines/{name}/harnesses` for the
machine that would run the agent. This only reads the last explicit check; an
unchecked machine returns an empty list. Page loads and picker opens do not
probe binaries or login stores. The gateway retains successful snapshots for its
process lifetime; a gateway restart leaves them unchecked again.

The Refresh button above Spawn calls
`POST /api/cluster/machines/{name}/harnesses/refresh` for every ready runner
machine in one action. That endpoint — and an external-harness spawn or restart
against a machine with no cached snapshot (`ensure_machine_harnesses`) —
dispatches `harness_probe` to its runner, which answers from
`probe_local_harnesses()`. Concurrent refresh requests for one machine share the
same in-flight probe, owned by the leading request. Cancelling a follower
does not cancel that work; cancelling the leader settles all followers without
replacing the snapshot. A failed refresh preserves the prior snapshot and is
reported to the caller. A name no machine carries answers 404, and a machine
without an agent-runner answers 503. Unchecked never means not installed.
The route contract declares refresh retry-safe: repeating it only inspects CLI
availability and replaces the snapshot; it does not launch or authenticate a
session. The browser still makes one request per ready machine on each explicit
refresh.

Each row carries the probe's `status`, `reason`, `models`, and `default_model`
unchanged, plus `launchable`, which the gateway composes from three facts: a
launcher for that harness exists in this build (`LAUNCHABLE_HARNESSES`), the
machine reports `available`, and an external harness reports at least one model
(the built-in runtime needs neither an external CLI nor probed models). A harness
can therefore be installed and signed in and still not launchable. The form keeps
such a row visible and disabled; creating an agent the machine cannot start
would only look like success.

## Resuming after a provider authentication failure

The hosted runner records a rejected credential revision and the original
process identity with the authentication halt. A fresh operator message permits
an admission check. The runner reads the provider's credential store, asks the
provider's local CLI to confirm sign-in, and checks that the revision stayed
stable during the probe. The old process must have a durable isolation receipt
before the runner opens a new generation. Unobservable isolation or a missing
credential revision keeps the halt in force. Supported revision sources are
Claude Code's `.credentials.json`, Codex's `auth.json`, and Antigravity's CLI
OAuth store. The durable receipt contains a credential digest and process
facts. Before the authentication retirement migration is explicitly applied,
a 401 still halts foreground admission and retires the original CLI. An
authentication halt without a durable isolation receipt stays in force.
