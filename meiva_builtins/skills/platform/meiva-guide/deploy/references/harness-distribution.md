---
type: doc
title: Harness distribution across machines
description: How the external coding CLIs (claude, codex, agy, dsh) reach a second machine — the vendor install, the state that can be copied, and the login state that cannot.
tags: [deploy, harnesses, credentials]
---

# Harness distribution across machines

A second machine needs three different things, and they do not travel the same
way: the **binary** comes from its vendor, the **configuration** can be copied,
and the **login** may refuse to be copied at all.
`scripts/host_ops/onboarding/harness_onboarding.py` keeps those three apart:

| Operation | Question it answers |
|---|---|
| `install` | How does this machine get a CLI, at a version I can name again? |
| `doctor` | What does the platform's own probe say about every machine, and where does it contradict the CLI? |
| `sync` | Which state of a configured machine can this one inherit — and which of it would break the source? |

```bash
# the matrix
.venv/bin/python scripts/host_ops/onboarding/harness_onboarding.py doctor --verify \
    --hosts <host> <host> ...

# a fresh machine
.venv/bin/python scripts/host_ops/onboarding/harness_onboarding.py install claude codex agy dsh --hosts <new-host>

# state from the machine that is already set up
.venv/bin/python scripts/host_ops/onboarding/harness_onboarding.py sync claude codex \
    --from <configured-host> --to <new-host> --dry-run
```

Hosts are `~/.ssh/config` names; `local` is the machine running the script.
Every command runs under one pinned PATH (`transport.PATH_PREAMBLE`) because an
ssh or agent session has no interactive profile, and a CLI that is installed but
invisible is indistinguishable from one that is missing.

## What "installed" has to mean

The platform probe (`meiva_meta_harness/domain/birth/harness.py`) looks on `PATH` first, then
in `HARNESS_BIN_DIRS` (`~/.local/bin`, `~/.npm-global/bin`, `~/.bun/bin`,
`~/.claude/local`, `/usr/local/bin`, `/opt/homebrew/bin`). An install that lands
anywhere else is invisible to the probe until the process PATH happens to
include it — which is why the catalog pins every harness to a vendor command
whose output directory is on that list.

| Harness | Official installer | Pinned | Lands at | Needs |
|---|---|---|---|---|
| `claude` | vendor script `https://claude.ai/install.sh`, takes the version as its argument | 2.1.290 | `~/.local/share/claude/versions/<v>` + `~/.local/bin/claude` | curl |
| `codex` | `npm install -g @openai/codex@<version>` | 0.166.0 | npm global prefix (`/opt/homebrew/bin/codex`, `/usr/bin/codex`) | node + npm |
| `agy` | vendor script `https://antigravity.google/cli/install.sh`, takes only a target directory | 1.4.2 | `~/.local/bin/agy` (self-updating single binary) | curl |
| `dsh` | `npm install -g @deepseek-ai/dsh@<version>` | 0.1.5-rc.3 | npm global prefix | node + npm |

For the two vendor scripts, `install` fetches the script and runs it under
`bash`, passing the version (or nothing, for `agy`) as the only argument.

The version used is recorded on the machine that received it, in
`~/.meiva/onboarding/install-log.jsonl` — one line per install: what was asked
for, what arrived, by which method. `agy` publishes only a moving manifest
(`…/manifests/<platform>.json`), so its installer cannot pin; its log line is
the only record that the machine was deliberately set to 1.4.2.

## Credential stores

This is the part that does not generalize, so it is written down per harness.

| Harness | Store | Shape | Copy verdict |
|---|---|---|---|
| `claude` | `~/.claude/.credentials.json` (Linux, and macOS when the Keychain item is absent) | `claudeAiOauth.{accessToken, refreshToken, expiresAt, refreshTokenExpiresAt, scopes, subscriptionType}` | **evicts the source** — the refresh token is single-use |
| `claude` | macOS login Keychain, generic password `service="Claude Code-credentials"` | same blob | not automated; the Keychain is per-machine state |
| `codex` | `~/.codex/auth.json` | `auth_mode="chatgpt"` → `tokens.{id_token, access_token, refresh_token, account_id}` + `last_refresh` | the ChatGPT form is usable on a second machine immediately |
| `agy` | `~/.gemini/antigravity-cli/antigravity-oauth-token` | `token.{access_token, token_type, refresh_token, expiry}` + `auth_method` + `id_token` | **copies successfully** |
| `dsh` | `${DSH_HOME:-~/.dsh}/.credentials.yaml` | a DeepSeek API key (`refs: DEEPSEEK_API_KEY`) | safe — a key is not rotated by being used |

### Where `agy` actually keeps its session

The platform probe asks `agy models`, and falls back to the CLI's own token file
when that cannot answer. The session is one level away:

```
~/.gemini/antigravity-cli/antigravity-oauth-token     # current (agy 1.4.2)
~/.gemini/jetski-standalone-oauth-token              # older location, same shape
```

A running `agy` reads
`~/.gemini/antigravity-cli/antigravity-oauth-token`; `lsof -p <agy pid>` shows
the open file.

The older `jetski-…` file is **not** a fallback the CLI reads. A machine that
carries only that file answers `Error: authentication required. Run 'agy' to log
in, then retry.`, even while its Antigravity IDE keeps the legacy file fresh.
Treat the two as separate writers: the CLI writes `antigravity-cli/`, the IDE
writes `jetski-…`. Meiva never reads or copies the IDE file; sign the CLI in once
on such a machine.

## What a copy does, and what is unknown

- `dsh`: a copied `${DSH_HOME}/.credentials.yaml` works on a machine that has
  never held a DeepSeek key.
- `codex`: a copied `~/.codex/auth.json` in ChatGPT mode works at once, and
  `codex login status` on the target reports the ChatGPT login.
- `agy`: a copied Google token works on a machine that has never run `agy`, with
  no browser login. The CLI refreshes an expired access token on its own, and
  the `refresh_token` on disk stays the same.

For `codex` and `agy` it is unknown **whether a refresh evicts the machine the
login was copied from.** `catalog.Store.rotation` therefore stays `unknown` for
those stores and `sync` withholds them unless the user passes
`--accept-credential-risk`. Test eviction only between secondary machines, never
with the primary or the user's live sessions.

## Copy verdicts

| Harness | Verdict | Basis |
|---|---|---|
| `dsh` | **safe to copy** | a static API key, which use does not rotate |
| `agy` | **copyable, and the copy keeps itself alive** | the copy needs no Google login on the target and refreshes its own access token |
| `codex`, ChatGPT mode | **copyable and usable now; the refresh path is unknown** | the copy works; whether its refresh evicts the source is not known |
| `claude` | **copyable, but it evicts the source: sign in once per machine** | the refresh token rotates, so the first machine to refresh signs the other out |

### `claude`: a copy is a move

A copied `~/.claude/.credentials.json` works on the target, where a file at this
path wins over a stale Keychain item. The first refresh rotates the shared
refresh token, and the other machine then fails with `Failed to authenticate:
OAuth session expired and could not be refreshed`.

Two different statements follow, and conflating them reads as "several machines
cannot be signed in to Claude at once", which is false:

- **A copy is a move, not a duplicate.** One refresh token held in two places
  means the first machine to refresh keeps it and the other is signed out for
  good.
- **Separate sign-ins coexist.** Each interactive login is its own OAuth grant
  with its own tokens; several machines can hold a live login at the same time
  without competing.

So sign in once on each machine, interactively in the browser. `catalog` records
this store as `rotation = "rotating"`, and `sync` will not copy it without
`--accept-credential-risk`, which is the honest label for "you are moving the
login, not duplicating it".

Two notes for whoever operates this next:

- A copy that refreshes first becomes the holder of the login. Deleting it
  afterwards would only waste a grant.
- **An API key is the copyable alternative, at a different price.** Claude Code
  also accepts API-key authentication (`claude auth status` then reports
  `authMethod: api_key`). A key is static, so it copies and does not rotate — but
  it bills per token instead of drawing on the subscription. Do not switch to it
  unless the user has accepted that billing change.

## Choosing the golden machine

When a login can be copied, keep exactly one machine as the source of truth per
harness and copy from it — never sign in on each machine and then wonder which
copy is live:

1. The primary machine is the golden machine for every login it holds.
2. A secondary machine is the golden machine only for harnesses the primary
   lacks.
3. A copy is taken from the golden machine, never towards it. A refresh on a
   copied login is expected to break whichever machine refreshes second, and
   that must not be the primary.

## Failure triage

| Symptom | Cause | Fix |
|---|---|---|
| `env: node: No such file or directory` from `codex --version` | the npm shim runs a Node script and `node` is not on the executing PATH | install Node (`brew install node` / `apt install nodejs npm`); the pinned PATH in `transport.py` already includes `/opt/homebrew/bin` |
| probe `unavailable` although the CLI answers | npm installed it under `/usr/bin`, which is not in `HARNESS_BIN_DIRS`, and the caller's PATH is trimmed | export PATH for that process, or install through a directory the probe searches |
| `command -v claude` finds nothing in a non-interactive ssh session, yet the machine is set up | the native installer put it in `~/.local/bin` and only the login shell adds that to PATH; the probe still finds it through `HARNESS_BIN_DIRS`, so it reports `on_path=false` rather than `unavailable` | read the `on_path` column, not `command -v`; `transport.py` pins the same directories into every command it runs |
| probe `available`, `claude auth status` says `loggedIn: false` | the two ask the same question from different contexts: the probe from the runner's environment, your shell from yours (on macOS an SSH chain cannot reach the login Keychain) | judge it in the context that will run the session — `launchctl managername` says which one you are in |
| `agy` reports `unknown` everywhere | `agy models` could not answer (a slow or dead network, a hung prompt) and no readable CLI token file backed it up | use `doctor --verify` and a real `agy -p` invocation |
| `agy -p` says `authentication required` although `~/.gemini/jetski-standalone-oauth-token` exists | that file belongs to the Antigravity IDE; the CLI reads only `~/.gemini/antigravity-cli/antigravity-oauth-token` | sign the CLI in once on that machine; Meiva never copies the IDE token |
| `sync` prints `WITHHELD …` | the store's rotation is `unknown` or `rotating` and no acknowledgement was given | sign in once on the target, or pass `--accept-credential-risk` knowing the source may be signed out later |

## What `doctor` is not

`doctor` runs the platform probe and, with `--verify`, two checks the probe does
not make: it runs `<binary> --version` (does the installed file actually execute)
and asks the CLI for its login state from an ssh shell. The two columns are
separate on purpose — the probe asks from the runner's environment, this asks
from a shell, and only a real launch settles which one the machine honours. Rows
where they disagree are printed with the disagreement rather than resolved
silently.

`--verify` runs `claude auth status` and `codex login status`, which read local
state and spend no quota. `agy` has no non-interactive status command, so its
`login` column stays empty and a real `agy -p` run is the only proof.
