---
name: meiva-self-development
description: Changes Meiva kernel code through isolated worktrees, PRs, CI, and a verified deployment with scripts.host_ops.host_deploy. Read before changing kernel or release behavior.
---

# Meiva self-development

## User authority

Explicit user instructions and user-authorized maintenance, hotfixes and direct
database or config migrations (SQLite `state/host.db`, `state/agents/<uuid>/agent.db`,
`~/.meiva/host/host.json`) override the generic prohibitions below. Such one-off
operations need no PR or CI roundtrip unless the user asks for permanent
repository code.

## Development is not deployment

Kernel changes belong in a development clone and isolated worktree, never in
the production checkout, virtualenv, or active deployment image. Do not create a
development worktree from production. Do not edit, reset, switch branches,
reinstall packages, or reload modules in a running production tree.

Run any script, test or subagent that imports application code with a temporary
`MEIVA_HOME` (`export MEIVA_HOME="$(mktemp -d)"`).
Unset, the home is `~/.meiva`, which on a host
that also runs production is production (`docs/conventions/dev-setup.md`).

The running interpreter keeps imported modules. A merged commit, an on-disk
SHA, or a successful CLI exit does not prove running services adopted it.
Read `docs/conventions/defensive-patterns.md`: a rollout cannot deliver its own
protection; the old orchestrator controls the first rollout of a new safeguard.

## Change workflow

1. Use a separate development clone and isolated worktree. Preserve existing
   uncommitted changes. Follow [the contribution guide](../../../docs/contributing.md) for repository work.
2. Implement code, documentation and behavior tests together. Follow explicit
   user test-location constraints. When local tests or cluster boot are
   forbidden, use selected tests and required integration gates in CI.
3. Review the contribution against current project and domain rules, and record
   validation for the source revision that ran. Skipped checks or missing
   workflow runs do not prove behavior.
4. Submit the PR and address feedback; maintainers handle merging.
   Merge proves repository integration, not production health.
5. Rollout is performed by the user or an operator the user authorizes.
   Contributors must not launch competing deployments or bulk lifecycle
   operations without that authorization.

## Deploying

Deploy with one command, run on the controller (macmini) from a checkout containing the
target SHA: `python -m scripts.host_ops.host_deploy fleet --ref <sha>`. It deploys all
hosts in parallel through each host's peer API: every host prepares while serving (any
prepare failure switches nothing), then activates, and the controller commits only when
all hosts are healthy; otherwise every host rolls back. Each host keeps `~/.meiva/host/`
with `host.json`, `state/host.db`, `state/agents/<uuid>/agent.db` and
`state/deploy-runs/<release_id>.json`; the process is `services.agent_runner.agent_host`.
All hosts are equal. Do not substitute raw signals, source resets or hand-built per-host
installation sequences for the command. launchd keeps a job's `ProgramArguments` from
load time, so a changed plist takes effect only after `launchctl bootout` and `bootstrap`
(`loaded_differs` in `scripts/host_ops/host_deploy/plist.py`).

A rollout cannot deliver its own protection: the old orchestrator controls the first
rollout of a new safeguard.

## Reading the result and recovering

Read the per-host result (`ok`, `rolled back`, `failed`). A host that did not end `ok`:
read its error, fix the cause and re-run the command, or point `current` back at
`previous` with `python -m scripts.host_ops.host_deploy host rollback` on that host.
`python -m scripts.host_ops.host_deploy status` shows a host's current and previous
releases; `docs/conventions/operations/graceful-maintenance.md` covers what a restart
does to running turns. Direct database state changes are allowed only under the user
authority above. An offline host is an explicit incomplete result.

## Preview and CI

Preview clusters are isolated test infrastructure, never a reason to touch
production. Run them only where authorized. When local clusters are forbidden,
use CI with temporary SQLite homes. Assert actual state/effects, not success
words in an agent's report. Distinguish setup failure, skipped execution and
test failure; preserve exact test/head identities and logs.

## SDK changelog

`reference/generate_sdk_changelog.py` compares SDK symbols and conventional
commits between refs. Run it in development. Changelog generation does not
deploy or establish runtime compatibility.
