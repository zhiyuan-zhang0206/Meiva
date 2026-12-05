# Repository Automation

## Proof workflow triggers

Proof workflows use path-filtered push/PR entry points; job predicates can
further restrict execution. `tests/ci/test_workflow_paths.py` checks every
workflow push/PR event for nonempty `paths` / `paths-ignore` or an explicit,
event-specific exemption, rejecting stale exemptions. Branch/tag/activity
filters alone do not qualify. Schedules and other event kinds are outside
that guard.

## `workflows/attribution-gate.yml`

The job comments when a Meiva pull request is missing agent attribution.
`tests/harness/test_attribution_gate_workflow.py` covers the shell:
[the attribution gate](attribution-gate.md).

## `workflows/ci-rerun.yml`

A failed or cap-cancelled completed CI run can dispatch one rerun of its failed
jobs: `cancelled` is included alongside `failure`, because a job hitting its own
`timeout-minutes` cancels the run and the next attempt usually passes (cap-cancel
class). The workflow records its marker on the PR and refuses an unbounded rerun
loop; the single-attempt, superseded-head, and newest-run guards also bound the
residual — a deliberately cancelled run is re-run at most once, since GitHub
exposes no cancel reason to distinguish it. A still-red run returns to normal
maintainer triage.

The trigger whitelist is per-workflow: `CI` pull-request runs and `Release gate` push runs
(the verification of a merge to `main`) are retried; every other workflow is left to manual
triage. A push run has no pull request to re-read, so its guards are: first attempt only, the
newest run of its commit, `main` of this repository, and never a `cancelled` run (a queued
verification that a newer merge superseded ends `cancelled` and must stay cancelled).

The same completion event reports three checks on `main`: push verification
(after its one automatic rerun), scheduled release certification, and nightly CI.
If GitHub refuses to start a push retry, the issue explains that the first result
could not be confirmed. Each check owns an issue and closes it on its next
successful result. The listener checks GitHub's current run before writing so
an older completion cannot undo the latest result.

## CI failure issues

The clock-shift matrix, random-order suite, nightly full-suite verdict, and
scheduled audits also own issues. `actions/sync-ci-issue` uses the job's
`GITHUB_TOKEN` to keep one issue per check. The issue links to the exact run
attempt and stores its last observed run and attempt numbers. Each check
serializes issue writes, and repeated events for the same result leave the
issue alone. Issues close on a successful run of the same check and reopen
on recurrence. An inline reporter checks newer source jobs for a verdict
before updating the issue. The ordering also applies when no issue exists. Inline reporting errors are
visible in Actions and leave the source workflow's verdict intact. GitHub
repository issue subscriptions deliver notifications.

## `workflows/cache-warm.yml`

CI runs on pull requests only, and a hosted cache written by a PR run is visible
to that PR alone; only the default branch's caches are shared. This workflow runs
on every push to `main` and on manual dispatch, with
`concurrency.cancel-in-progress: true` so newer merges supersede in-flight runs.

- **Dependency caches (`decide` -> `python`, `node`, `native`)**: `decide` checks
  whether any of the seven cache-key inputs (`uv.lock`, `.python-version`,
  `.pre-commit-config.yaml`, `ui/web/pnpm-lock.yaml`,
  `base/cluster/dataplane/runtime_binaries.py`, `.github/actions/**`, or
  `.github/workflows/cache-warm.yml`) changed since the last successful
  `cache-warm.yml` run on `main` (so a cancelled intermediate run cannot drop a
  dependency warm-up; `workflow_dispatch` always warms). When matched, the
  install jobs run the same steps and keys as `ci.yml` (uv, pre-commit
  environments, pnpm store, Postgres/Redis packages, the vendored Postgres
  runtime, Playwright).
- **Static-lane test result cache (`test-cache-plan` -> `test-cache-seed` ->
  `test-cache-save`)**: restores the latest `test-pass-main-` cache and computes
  cacheable misses with the exact same runner container digest and pytest
  arguments as `ci.yml`'s `test-cache-report`; when misses exist, `test-cache-seed`
  runs only the missing static tests and `test-cache-save` merges their passes
  back into `test-pass-main-<run_id>-<attempt>` (zero misses skip pytest). Pull
  requests in `ci.yml` read `test-pass-main-` to report potential hits after static
  execution and only write their own PR-scoped entries. Nightly full runs on
  `main` write a fresh baseline without carrying forward stale entries.

## `workflows/ci-runner-image.yml`

Builds, smoke-tests, and publishes the pre-baked Ubuntu 24.04 Linux CI runner
image (`ghcr.io/<owner>/meiva-ci-runner`, defined in `ci-image/Dockerfile`) with
PostgreSQL 17 host tools, pinned PgBouncer and Redis 8.2, the vendored Zonky
PostgreSQL + pgvector runtime (`CI_VENDORED_RUNTIME_ROOT`), pinned `uv` and
CPython (`.python-version`), Node.js 22 (`npm` and Corepack `pnpm`), Playwright
Chromium OS libraries, and a non-root `runner` user (`UID 1001` / `GID 1001`).
Pull requests touching the image or its pinned inputs build and run the UID 1001
smoke suite without pushing; pushes and manual dispatches on `main` publish
`:main` and `:sha-<commit>`, record the immutable `sha256` digest, and verify
the published image inside a GitHub Actions `container:` job.

## `workflows/update-model-pricing.yml`

A daily schedule (plus manual dispatch) runs the strict provider adapters in
`scripts/model_registry/update_model_pricing.py`. No change is a no-op. A verified source change
appends an effective-dated period and synchronizes each provider plugin's flat
runtime rate to the period covering the run. The fixed
`meiva-bot/model-pricing` branch opens or updates a review-only PR, then explicitly
dispatches `ci.yml` because GitHub suppresses recursive workflow events created
by `GITHUB_TOKEN`.

The write-enabled job executes updater code from protected `main`; the mutable bot
branch is mounted only as an isolated candidate worktree. Its archive and
provider sources are parsed as data by the trusted updater, never imported or
executed. Future effective windows are copied into the PR body for review.

## `workflows/scheduled-audits.yml` — dependency audit

The `dependency-audit` job, on a weekly schedule (plus manual dispatch), runs `scripts/ci/dependency_audit.py`:
`uv audit` over `uv.lock` (severity looked up in OSV, since its JSON carries
none), `pnpm audit` over `ui/web` using the canonical npm advisory registry, and
the version constants Meiva downloads outside the lockfiles (zonky Postgres,
pgvector, otelcol-contrib, uv, pnpm, Grafana)
against each upstream's newest release. One issue, found by its marker, is
opened or updated while any advisory is high, critical or ungradable or any
pin is behind, and closed on a clean run. The issue links to the audit's run
summary for the full findings table. The PR-time `dependency audit` job in
`ci.yml` stays informational and never blocks. The report changes no pin:
moving one is a dependency upgrade that needs approval. Package acquisition still
uses its configured transport; only the audit's advisory request selects
`https://registry.npmjs.org`. A registry/tool error is an incomplete failed run,
and has its own failure issue. A completed audit closes the execution failure issue.
The findings issue closes when the audit is clean.

The canonical uv and pnpm pins live in `base/host/tool_pins.py`; provisioning and
every `setup-uv` and `pnpm/action-setup` input mirror those versions. The weekly
report derives its isolated `uvx` audit runner from that same uv pin, including
when an operator invokes the report with an older installed toolchain. PR-time CI
uses the installed pinned `uv audit` and `pnpm audit` directly. The audit job
populates neither the project wheel cache nor the pnpm store cache.

## `workflows/scheduled-audits.yml` — secret scan of full history

The `secret-scan-history` job, on a nightly schedule (plus manual dispatch, main only), runs `gitleaks git` over
every fetched ref's whole history with the same `.gitleaks.toml` as the PR
check. The required `secret scan (Gitleaks)` check in `ci.yml` scans only a
change's own commits (or a bounded recent window of 50 commits on manual
dispatch on `main`) unless `.gitleaks.toml` itself changed, in which case
`ci.yml` fetches all remote branches and tags, unshallows the checkout, and
runs the full-history scan before merge (`timeout-minutes: 35`). On a non-zero
Gitleaks exit, both workflows project only redacted location metadata
(`RuleID`, `Commit`, `Date`, `File`, `StartLine`-`EndLine`, `Fingerprint` —
never `Secret`, `Match`, or `Message`) from the temporary JSON report to stdout
and `$GITHUB_STEP_SUMMARY`, delete the temporary file, and exit with Gitleaks'
status code. The scan's failure issue links to the run and closes when the
full-history scan passes.

## `workflows/audit-branch-protection.yml`

A weekly schedule (plus manual dispatch) runs
`scripts/audit/branch_protection.py` with read access to GitHub's live branch
protection and workflow registry. The script compares live GitHub protection
against the canonical required-check contract in
`scripts/audit/analysis/protection.py`, verifying exact required contexts,
non-strict update policy, admin enforcement, and active `ci.yml` / `ci-rerun.yml`
workflows.

Drift and a failed measurement keep the run red and update the same issue.
The run log records the audit outcome. The next successful audit closes the issue.

## Key dependencies

- [.github](README.md) — parent overview and the protected CI check names.
- [Scripts](../scripts/docs/scripts.md) — audit and model-pricing implementations.
