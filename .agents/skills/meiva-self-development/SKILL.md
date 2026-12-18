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

## Deployment gates

Deploy with `scripts.host_ops.host_deploy` (`python -m scripts.host_ops.host_deploy --help`;
`inspect`, `host`, `web`, `fleet --transport peer`). Each host keeps `~/.meiva/host/`
with `host.json`, `state/host.db`, `state/agents/<uuid>/agent.db` and
`state/deploy-runs/<release_id>.json`; the process is
`services.agent_runner.agent_host`. Do not copy historical
drain timeouts or assume old code understands a new flag. Record before rollout:

- Exact machine, user, unit home and ports. Local process listings cannot
  establish remote machine state.
- Fixed target SHA; current installed/running versions; host runtime,
  schema compatibility.
- No conflicting rollout, live lease or unauthorized lifecycle actor.
- Validation evidence for the target revision and its compatibility boundaries.
- Verified recovery point and supported rollback or fix-forward plan.
- Safe bootstrapping under the old imported orchestrator.

Deploy only through `scripts.host_ops.host_deploy` (`host activate`, `fleet`, or the
cutover bootstrap for a one-shot plist migration), by fixed SHA, canary host first. Start the
canary while main's CI runs and promote the fleet only when both are green. All hosts are
equal: a host is skipped only for a stated, current blocker, and still receives deploys it can
take. Check `uptime` on each target first; a loaded host misses the health timeout and rolls
back. launchd keeps a job's `ProgramArguments` from load time, so a changed plist takes effect
only after `launchctl bootout` and `bootstrap`; a restart or `kickstart` keeps the old
arguments (`loaded_differs` in `scripts/host_ops/host_deploy/plist.py`).

Prepare downloads, builds and remote backup transfer while serving when the
supported protocol permits. Never remove recovery gates to shorten maintenance.
Report actual phase elapsed time and failed-host state. Docker is not a deployment prerequisite.

## Verification and recovery

Use the `host_deploy` commands for deployment; do not substitute raw signals,
source resets, or hand-built per-host Git/package installation sequences.
Direct database state changes are allowed only under the user authority above.

Verify every participating unit's target, installed and running versions,
service identities/start times, readiness, maintenance state and its release,
and representative agent claim/exec progress. Disabled services and stopped
schedules must remain so. Hosted agents need an actual host consumer, not a
separate PID per agent.

Do not declare success from a filtered roster, pointer, CLI exit, or stale
health response. An offline host is an explicit incomplete result.

If rollout fails, preserve evidence and read
`python -m scripts.host_ops.host_deploy status` (the host home's current and previous
releases) and `docs/conventions/operations/graceful-maintenance.md`. Confirm no stop or start is still running and
schema compatibility before acting. Do not blindly retry
updates or reset production source. If no supported safe path exists, report
the precise blocker and request a scoped recovery decision.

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
