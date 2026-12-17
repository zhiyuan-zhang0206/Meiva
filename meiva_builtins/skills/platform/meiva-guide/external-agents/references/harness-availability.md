# Why a harness shows unavailable

`meiva harness status` asks whether this machine can run each harness, and answers with one of
three states per row. The state alone is not a diagnosis. This page explains what each state
proves, the order to check things in, and two cases where a machine that is signed in looks
signed out.

## Three states

```sh
meiva harness status
```

The command probes **the machine it runs on** every time it is called, running each harness CLI.
It takes a few seconds, mostly for `agy`'s catalogue fetch. Each row carries a `status`, a
readable `reason`, the resolved `binary`, `on_path`, the live `models` the CLI offers, and
`default_model`.

| `status` | what it proves | what it does not prove |
|---|---|---|
| `available` | the CLI was found, it or its stored credential shows a live sign-in, and its live model options were read. `meiva`, the built-in runtime, is `available` without either | that a turn succeeds: the probe starts no turn and spends no quota |
| `unavailable` | the binary was not found, **or** the CLI reports no sign-in, **or** a credential that cannot renew itself has expired | that the machine has no login: see *Two false alarms* |
| `unknown` | the CLI is installed, but its login state or model options could not be read (a timeout, unrecognizable output, or a credential store that is missing, unreadable, or holds only an account record) | **not** "signed out". Nobody could prove it either way |

Nothing gates a spawn on this probe. Birth refuses only a harness this build has no launcher
for. A spawn on a harness that probes `unavailable` is accepted, and its first turn then fails.
Read the row on the target host before you spawn there.

## The check, in the order the probe runs it

### 1. Is the binary there?

```bash
command -v claude codex agy
```

A harness session starts from an allowlisted environment, so the probe does not trust PATH
alone. It looks on its own PATH first, then in `~/.local/bin`, `~/.npm-global/bin`,
`~/.bun/bin`, `~/.claude/local`, `/usr/local/bin` and `/opt/homebrew/bin`. `on_path=false`
means one of those directories held the binary and PATH did not. That is not a fault. An install
anywhere else stays invisible to the probe.

### 2. What does the CLI say about its own login?

| Harness | Login command | Bound |
|---|---|---|
| `claude_code` | `claude auth status --json` | 8 s, tried once |
| `codex` | `codex login status` | 8 s, tried once |
| `antigravity` | `agy models` (fetches the catalogue) | 18 s, then one retry of 8 s |

After sign-in is established, the probe reads the live model catalogue:

- Claude Code: its `initialize` response, 12 s.
- Codex: its app-server, 10 s plus one 10 s retry.
- `agy`: reuses the `models` output.

An empty or unreadable catalogue turns the row `unknown`, and the failure is appended to
`reason`. To ask the same questions yourself:

```bash
unset ANTHROPIC_API_KEY; claude auth status --json   # loggedIn, authMethod
codex login status
agy models
```

Unset `ANTHROPIC_API_KEY` first. With it exported, `claude auth status` reports `api_key` and
describes your shell, not the machine. The probe builds its own environment. If the CLI cannot
answer, the probe falls back to the stored credential.

### 3. What does the stored credential prove?

| Harness | Store | Counts as signed in |
|---|---|---|
| `claude_code` | `~/.claude/.credentials.json` | a token whose refresh deadline is in the future. A past access-token expiry only schedules the next refresh |
| `codex` | `~/.codex/auth.json` (or `$CODEX_HOME/auth.json`) | an API key or a ChatGPT token set. The file records no expiry, so `last_refresh` is reported as age |
| `antigravity` | `~/.gemini/antigravity-cli/antigravity-oauth-token` | an access token. Its expiry is reported as age, because the CLI renews it |

An account record is not evidence. `~/.claude.json` keeps `oauthAccount` after the login behind
it died, so a store holding only that record reads `unknown`. Claude Code's `loggedIn: true` is
local too: a past `loginExpiresAt`, the hard end of an interactive login that no refresh moves,
reads as signed out. Only the CLI's own store counts. The Antigravity IDE's
`~/.gemini/jetski-standalone-oauth-token` is never read by `agy`.

When `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) is configured for Claude Code, the
launch, its probe and its credential checks use it. Codex and `agy` never see it.

### 4. Across machines

From a Meiva source checkout:

```bash
.venv/bin/python scripts/host_ops/onboarding/harness_onboarding.py doctor --verify \
    --hosts macmini company-mini company-air macbook-air
```

`doctor` prints each machine's probe row. `--verify` adds, as separate columns, whether the
binary runs (`<binary> --version`) and what the CLI says about its login. A row whose sources
disagree is printed with the disagreement. `agy` has no non-interactive status subcommand, so
its login column stays empty.

## Two false alarms

**macOS over SSH.** Claude Code keeps its token in the login Keychain. A process on an SSH or
agent chain cannot unlock it, so the CLI answers "not logged in" for a login that works in the
desktop session. `launchctl managername` prints `Aqua` for the desktop session and
`Background` for SSH or agent chains. Judge the login from the context that will run the session.

**A missing `~/.claude/.credentials.json`.** On macOS a correctly signed-in machine often has no
such file, because the token lives in the Keychain. Its absence means nothing. That is why the
probe asks the CLI first.

## Say what you know

A row describes an installed binary and a credential store. The only proof that an agent runs
is a real spawn: give it work that needs a tool call, read the turn, then stop it. Never report
`unknown` as "not installed" or "not logged in". When `reason` already names the fix (`Run
claude once and sign in`), give that sentence as the answer.

## Where the pieces live

- the probe and its three states: `base/agents/birth/harness.py`, with the login commands and
  bounds in `base/agents/birth/harness_cli_login.py` and `base/agents/birth/harness_model_probe.py`
- the install directories and a session's PATH: `base/host/env/harness_binaries.py`
- installing a CLI and copying state between machines: `scripts/host_ops/docs/harness-onboarding.md`
