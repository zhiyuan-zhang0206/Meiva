# Harness Availability

## Local probe

`meiva harness status` reports one row per harness for this machine.
A row carries a status — `available` (installed, the CLI reports signed in, and live
model options read), `unavailable` (not installed or the CLI reports no sign-in) or
`unknown` (installed, but the CLI's sign-in answer or live model options could not
be read) — plus a readable reason, the executable a session would start, whether
PATH led to it, `models` (`ProbedHarnessModel` entries with per-model
reasoning-effort options and default), and `default_model`.

The probe asks the CLI about its own login; it does not authenticate and never reads
the CLI's stored credential files. The CLI is the only owner of its login state:
`~/.claude/.credentials.json`, `~/.codex/auth.json` and
`~/.gemini/antigravity-cli/antigravity-oauth-token` are private to their CLIs, and
their presence, expiry or contents never determine a row. A CLI that cannot answer
(a timeout, a binary that will not run, or output naming no login state) leaves the
row `unknown`; Meiva never invents a sign-in or a sign-out from files.

`codex login status` exits 0 for every kind of login (ChatGPT account, API key, access
token, Bedrock) and words each one differently, so exit 0 alone means signed in. It exits
1 both when there is no login and when it could not check: "Not logged in" reads as signed
out, anything else as `unknown`. Its text can carry a masked key or an account email, so
the row's reason never quotes it.

Claude Code's `loggedIn` is a local answer: the CLI reports `true` for any stored
login, including one whose `loginExpiresAt` has passed. That field is the hard end
of an interactive `claude auth login` (30-45 days; no refresh moves it), so a past
`loginExpiresAt` reads as signed out.

All three CLIs use the user's own default login and config home under the OS
account `HOME`: the probe and a session read `$HOME/.claude`, `$HOME/.codex` and
`$HOME/.gemini` directly; a provider home is only a record/config path, never
`HOME`. Meiva supplies no subscription token, API key, config-dir override, or
copied login, and its closed CLI environment removes every ambient-auth and
config-dir variable.

The probe asks the CLI it owns: `claude auth status --json`, `codex login status`
or `agy models`. It runs through the same closed `EXTERNAL_PROBE` recipe a session
uses (`base/host/env/processes.py`): user account `HOME` (never a provider home),
caller `PATH` plus the install directories, XDG/DBus, proxies and OS keys, no
credential value, and each CLI's ambient-auth/config-dir variables removed. A timeout, a
binary that will not run, or output that names no login state leaves the row
`unknown`; no other source can answer for the CLI. `agy models` fetches the
catalogue over the network and can take a few seconds; the other two are quick local reads, bounded at 8s, so a CLI hanging on a login prompt reads `unknown`, never
"signed in". Every probe makes one attempt under its timeout: `agy models` (whose
answer is both the login evidence and the catalogue) is bounded at 18s
(`AGY_MODELS_TIMEOUT_S`), the `codex` app-server session at 10s, Claude's
initialize at 12s, and the local login reads at 8s; a timeout leaves the row
`unknown` without a retry.
The process table gives each external probe an owned session and supplies its stop target and
grace period. The Codex model probe closes its stdin and delegates process cleanup to that
lifecycle plan. Each CLI receives the closed environment for its harness.

Once sign-in is established, the probe queries
the CLI's live model and effort catalogue in parallel across external harnesses
(`agy` reuses its login stdout; `codex` also reads `account/read` and app-server
stderr to catch invalidated or already-used refresh tokens without rotating valid
ones and marks them `unavailable`); if the model catalogue cannot be read or
returns empty, the row degrades to `unknown` with the catalogue failure appended
to `reason`. Neither path starts a turn or spends model quota, and a sign-in or
model list nobody can prove stays `unknown` rather than an invented answer. A probed model the catalog has no price for is not
reported at probe time (the probe lists what a CLI offers, not what ran); a call the
catalog cannot price logs `llm_usage_unpriced`. When
PATH misses a user-level install the probe still looks in the conventional bin
directories, because an agent process starts without the interactive shell
profile; `on_path=false` says that is how the executable was found.

Recording and validating the harness is one slice: the launchers that actually
start a session on an external harness are separate, and they read this column
rather than re-deriving the choice.

## A message the host cannot hand over

The program can end before its session is ready (`HarnessStartError`), or the host itself can fail
while it prepares the message. The host tries again after 1, 2 and 4 seconds and counts each try:
after four in a row the timeline gets a failed line with the harness and its exit code, or with the
host's error (`refusal_note.py`). The queued messages stay queued; the next message starts four new
tries and all of them are delivered together. A host restart tries again too.

## Choosing a harness for a new agent

No spawn path reads the probe. Birth refuses a harness the target machine has no
profile for (`select_birth_profile`), and a Meiva Harness model
whose provider credential is not in the target machine's credentials file. That refusal names the
credential and reaches the creator from the web page, the SDK and another machine alike. A spawn on a
harness that probes `unavailable` is accepted, and its first turn then fails. The probe's only
readers are `meiva harness status` and the onboarding `doctor`
(`scripts/host_ops/onboarding/harness_onboarding.py`).

## Halting on a refused open

A session can refuse to open at all: the Meiva Harness reports a `configuration_error`
stream end, `agy` answers `session/set_model` with JSON-RPC `-32602`
(`Unknown model ID: <id>`) for a model outside its catalogue, and an external CLI asked to
resume a conversation it does not hold says so (`claude`: `No conversation found with
session ID`; `codex`: `no rollout found for thread id`; `agy`: JSON-RPC `-32002`).
The host itself refuses the first session after a restart when the session's record no
longer holds the last completed turn. Opening again fails the same way, so the host
records the refused configuration and closes admission for that Agent. Its pending input
stays queued and no new process starts, however often the delivery sweep wakes the lane.
The refusal is written to the Agent's timeline as a failed note, so whoever sent the
input sees why it waits. A changed model, reasoning effort or harness (`meiva agents
configure`) reopens admission; a host restart forgets the halt, and the next open
records it again if it is still refused. A lost conversation needs its record restored
or a harness change, which starts a new session with a handoff.

## An old harness process

The host records the process that writes an Agent's session, for every harness. After a host
that died without closing its sessions, the next one stops the recorded process and what it
started before it reads the session's record and tells the Agent about the stop. If the
process cannot be stopped, the session stays closed, the timeline names the PID, and the
lane retries recovery before it processes queued messages. See the
[decision](../../../../docs/decisions/runtime/processes/2026-12-23-the-old-harness-process-ends-before-the-session-resumes.md).

## Resuming a session binding

The host binds an external session when it opens, before the first input. The provider
keeps a conversation only once it has one, so a host that stops in between leaves a binding
that names nothing. The next open checks for the provider record first: without one the
binding is ignored and the Agent starts a fresh session with its full opening context when
new work arrives. Previously offered input waits for its writer's record. A readable record
that establishes the input was never consumed permits redelivery. A missing, unreadable or
incomplete record keeps the input undecided.

## Resuming after a provider authentication failure

The hosted runner records the original process identity with the authentication
halt. A fresh user message permits an admission check. The old process must
have a durable isolation receipt before the runner opens a new generation;
unobservable isolation keeps the halt in force. The runner then asks the provider's
local CLI for its own status through the session environment (`claude auth status
--json`, `codex login status` or `agy models`). The halt clears when that status
probe reports signed in; any other answer keeps the halt in force, and the user
can retry after signing in. Meiva reads no stored credential file to decide this,
so a stale file cannot clear the halt and a Keychain-only login is still visible
through the CLI's own answer. Before the authentication retirement migration is
explicitly applied, a 401 still halts foreground admission and retires the
original CLI.
