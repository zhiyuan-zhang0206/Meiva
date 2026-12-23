# .github

## What it is

`.github/` holds CI, proof, release and repository-automation workflows under
`workflows/` and the issue/PR
templates ([Issue Intake](issue-intake.md)).

GitHub-hosted runners: general CI and operational automation use
`ubuntu-24.04`, while app CI / release also use macOS 14. Public-repo hosted minutes let the same CI
lane run for the canonical repo and forks without repository gating. `ci-image/` and `workflows/ci-runner-image.yml` build and publish the pre-baked Ubuntu 24.04 runner image to GHCR ([Repository Automation](repository-automation.md)).

Each job provisions its own toolchain.

## Core responsibilities

### `workflows/ci.yml` — the repository's gate

One workflow for pull requests, the nightly full run of `main` and manual full-suite dispatch: the
classify gate, the sharded suites behind the four required check names, the
fail-closed backend test gate and the artifact rules are [The ci.yml workflow](ci-workflow.md).

### `workflows/ci-app.yml` — path-filtered native app gate

Changes under `ui/app/` or the app release/test tooling run Rust format,
desktop clippy on Ubuntu and macOS, an `aarch64` debug APK build after
applying the generated-project overlay, and the Android-overlay + updater-manifest
pytest files. The path filter keeps unrelated backend/frontend changes from
installing Tauri's native toolchain.

### `workflows/release-client.yml` — client releases

Releases are started by a person (`workflow_dispatch` only). It compares `ui/app` on `main` with the commit each
published update manifest names, packages the platforms that differ, and publishes one
`client-v<version>` release under GitHub Latest. A run with no app change stops after the
comparison.

### Native client build and release

`release-app.yml` builds the macOS DMG and signed updater archive.
`release-android.yml` builds the signed Android APK. `release-client.yml` downloads their
workflow artifacts and carries the other platform forward when one build is skipped. The
unified publisher verifies the six draft assets by SHA-256 before promoting the
draft to Latest. Standalone `app-v*` and `android-v*` push workflows publish
platform milestones and leave Latest with the unified release. Manual dispatches
produce workflow artifacts for inspection.

### Action pinning

Every `uses:` is pinned to a **commit SHA** with the human-readable version in a
trailing comment. A moving tag like `@v6` is a mutable pointer the action's owner
can repoint at any time, which is a supply-chain write into every CI run.
`dependabot.yml` watches the `github-actions` ecosystem weekly so the pins are
updated by a reviewable PR rather than drifting silently or going stale.

### Repository automation and external-state audits

Proof workflow triggers, CI reruns, official-price proposals and the weekly
branch-protection drift loop are detailed in
[Repository Automation](repository-automation.md).

## Key dependencies

- [Test Suite](../tests/docs/tests.md) — the suite the CI gates run.
- [Scripts](../scripts/docs/scripts.md) — `scripts/ci/cli.py` (`check_ci`) polls a PR's CI to a verdict;
  release scripts stage and publish the client release and build the app updater manifests; the branch
  audit compares GitHub's live protection state with `scripts/audit/analysis/protection.py`.
- [Meiva App](../ui/app/docs/app.md) — native app built and released by the two
  app workflows.
- The hosted runner image supplies the base OS; everything Meiva-specific is
  installed by the job's own steps, so a CI change never depends on out-of-band
  host state.

## Entry points

- Events: each workflow's own `on:` block owns its trigger list, and this node
  does not restate it — a copy drifts.
- Manual full run: `workflow_dispatch` on `ci.yml`; structure and secret-scan use fetched ancestry.
- Local verification: lint/codegen at commit, heavy checks at pre-push, and
  targeted tests — see the [hook runbook](../docs/conventions/runbook.md#git-hooks-pre-commit--pre-push).

## Notes

- **Artifact publishing never gates.** Every `ci.yml` upload continues on error;
  coverage data retries once and records any missing shard explicitly.
- **CI owns the merge gate.** Structural checks, code-comment migration and
  conditional codegen are described in [Structure and documentation gates](structure-gates.md).
- PR `classify` chooses suites, then [CI test selection](test-selection.md) governs
  backend subsets. Conservative fallbacks retain the full suite.
- Job names are surfaced to reviewers as check names; renaming one silently
  changes what a branch-protection rule matches.
