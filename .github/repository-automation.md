# Repository Automation

## Proof workflow triggers

Proof workflows use path-filtered push/PR entry points; job predicates can
further restrict execution. `tests/ci/test_workflow_paths.py` checks every
workflow push/PR event for nonempty `paths` / `paths-ignore` or an explicit,
event-specific exemption, rejecting stale exemptions. Branch/tag/activity
filters alone do not qualify. Schedules and other event kinds are outside
that guard.

## `workflows/ci-rerun.yml`

A failed or cap-cancelled completed CI run can dispatch one rerun of its failed
jobs: `cancelled` is included alongside `failure`, because a job hitting its own
`timeout-minutes` cancels the run and the next attempt usually passes (cap-cancel
class). The workflow records its marker on the PR and refuses an unbounded rerun
loop; the single-attempt, superseded-head, and newest-run guards also bound the
residual — a deliberately cancelled run is re-run at most once, since GitHub
exposes no cancel reason to distinguish it. A still-red run returns to normal
maintainer triage.

Only `CI` pull-request runs are retried; every other run is left to manual triage.

The same completion event reports the nightly CI result on `main`. The check owns an issue and
closes it on its next successful result. The listener checks GitHub's current run before writing
so an older completion cannot undo the latest result.

## CI failure issues

The scheduled audits also own issues. `actions/sync-ci-issue` uses the job's
`GITHUB_TOKEN` to keep one issue per check. The issue links to the exact run
attempt and stores its last observed run and attempt numbers. Each check
serializes issue writes, and repeated events for the same result leave the
issue alone. Issues close on a successful run of the same check and reopen
on recurrence. An inline reporter checks newer source jobs for a verdict
before updating the issue. The ordering also applies when no issue exists. Inline reporting errors are
visible in Actions and leave the source workflow's verdict intact. GitHub
repository issue subscriptions deliver notifications.

## `workflows/cache-warm.yml`

GitHub Actions scopes a hosted cache written by a PR run to that PR. Default
branch caches are shared with pull requests. This workflow runs
on every push to `main` and on manual dispatch, with
`concurrency.cancel-in-progress: true` so newer merges supersede in-flight runs.

- **Dependency caches (`decide` -> `python`, `node`, `native`)**: `decide` checks
  whether any cache-key input (`uv.lock`, `.python-version`,
  `.pre-commit-config.yaml`, `ui/web/pnpm-lock.yaml`,
  `.github/actions/**`, or
  `.github/workflows/cache-warm.yml`) changed since the last successful
  `cache-warm.yml` run on `main` (so a cancelled intermediate run cannot drop a
  dependency warm-up; `workflow_dispatch` always warms). When matched, the
  install jobs run the same steps and keys as `ci.yml` (uv, pre-commit
  environments, the pnpm store, and Playwright Chromium).

## `workflows/ci-runner-image.yml`

Builds, smoke-tests, and publishes the pre-baked Ubuntu 24.04 Linux CI runner
image (`ghcr.io/<owner>/meiva-ci-runner`, defined in `ci-image/Dockerfile`) with
`uv`,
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
`dev/meiva-bot/model-pricing` branch opens or updates a review-only PR, then explicitly
dispatches `ci.yml` because GitHub suppresses recursive workflow events created
by `GITHUB_TOKEN`.

The write-enabled job executes updater code from protected `main`; the mutable bot
branch is mounted only as an isolated candidate worktree. Its archive and
provider sources are parsed as data by the trusted updater, never imported or
executed. Future effective windows are copied into the PR body for review.

## `workflows/scheduled-audits.yml` — dependency audit

The `dependency-audit` job, on a weekly schedule (plus manual dispatch), runs `scripts/ci/dependency_audit.py`:
`uv audit` over `uv.lock` (severity looked up in OSV, since its JSON carries
none) and `pnpm audit` over `ui/web` using the canonical npm advisory registry. One issue, found by its marker, is
opened or updated while any advisory is high, critical or ungradable, and closed on a clean run. The issue links to the audit's run
summary for the full findings table. The report changes no pin:
moving one is a dependency upgrade that needs approval. Package acquisition still
uses its configured transport; only the audit's advisory request selects
`https://registry.npmjs.org`. A registry/tool error is an incomplete failed run,
and has its own failure issue. A completed audit closes the execution failure issue.
The findings issue closes when the audit is clean.

Workflows install `uv` without an exact patch pin and `pnpm` with a major-only
constraint (`11`). Both the weekly audit and PR-time CI run the installed `uv audit`
and `pnpm audit` directly. The audit job populates neither the project wheel cache
nor the pnpm store cache.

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
`scripts/audit/branch_protection.py` with the workflow's own token, which reads
the live branch state and the workflow registry. The script compares them with
the canonical required-check contract in `scripts/audit/analysis/protection.py`:
the exact required contexts and an active `ci.yml`.

The audit does not check whether the rules also bind administrators
(`enforce_admins`). They do not: an administrator can merge past the required
checks. This is the user's decision.

The audit does not check whether a branch must be up to date before it merges
(`strict`): only an administrator's token can read that setting. If it is turned
on by mistake, merging gets slower, because every pull request has to update and
run CI again; no unchecked code can reach `main` through it.

Drift and a failed measurement keep the run red and update the same issue.
The run log records the audit outcome. The next successful audit closes the issue.

## Key dependencies

- [.github](README.md) — parent overview and the protected CI check names.
- [Scripts](../scripts/docs/scripts.md) — audit and model-pricing implementations.
