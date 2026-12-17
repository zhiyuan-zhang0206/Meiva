# Host versioning — derived from the commit, no bump discipline

Meiva's host version is the date axis of the running build, derived from the
checkout's commit — never a hand-maintained number. This page is the policy
the content-channel gates compare against (task #2915 design §5.5; landed with
tasks #2915 / #3267).

## The version

- **Bare form:** `YYYY.M.D` from the commit date of the checkout's HEAD
  (`base/host/git/host_version.py:host_version`) — e.g. `2026.9.13`. This is the
  string every gate compares, so it always exists on every checkout-mode
  machine, advances by itself, and needs no release process.
- **Display form:** `YYYY.M.D+g<short-sha>` (`host_version_display`) — for
  humans only: log lines. Gates never see the suffix.
- **Fallback:** a checkout-less runtime (wheel install) falls back to
  `[project].version` in `pyproject.toml`, the repository's single product
  version, bumped only at a release milestone. It never selects the gate version
  in a checkout; it survives so the gate still has a value off a git checkout.
  When neither exists the caller surfaces "unknown" — never a guessed number a
  gate would trust.

## Release eligibility: timestamped CalVer tags carry `meiva-release/v1` certificates

The host version above answers "which tree is this machine running". A **release version**
answers a different question: "did this tree pass the release gate, and which channel promotes
it". The two never mix, and neither replaces the other; see the
[release-train and channel decision](../../decisions/engineering/tooling/2026-11-01-release-train-and-channels.md).

- **`vYYYY.MM.DD.HHMMSS[-hf<N>]` ⟺ the commit passed the release gate.** Every certified
  release is an annotated Git tag minted from the exact UTC second of certification (for example
  `v2026.11.01.183045`), carrying an embedded `meiva-release/v1` JSON block
  (`---BEGIN MEIVA RELEASE CERTIFICATE---` ... `---END MEIVA RELEASE CERTIFICATE---`) verified by
  `scripts/host_ops/release/release_target.py:parse_tag_certificate` and written by
  `scripts/host_ops/release/certify.py`. Lightweight tags, forged CalVer tags without a valid
  certificate block, or tags whose peeled commit disagrees with the certificate's 40-hex `sha`
  are rejected. No `release/<version>.json` files or reverse commits are written to `main`.
- **Post-release hotfix suffix (`-hf<N>`).** Forward fixes on `main` mint the next timestamped
  `vYYYY.MM.DD.HHMMSS` tag on the Release Train. Out-of-band hotfixes that branch from an earlier
  certified release commit (`hotfix_base != latest_head`) append `-hf1`, `-hf2`, ... in strictly
  monotonic order with `kind = "hotfix"` and `hotfix_of` naming the base release tag.
- **Moving channel tags (`channel/latest`, `channel/stable`).** Two moving annotated Git tags
  embed a `meiva-channel/v1` JSON pointer (`---BEGIN MEIVA CHANNEL POINTER---` ...
  `---END MEIVA CHANNEL POINTER---`). `.github/workflows/release-gate.yml` (6-hour scheduled
  Release Train plus manual/hotfix dispatch) advances `channel/latest`.
  `.github/workflows/promote-release.yml` invokes `scripts/host_ops/release/promote.py` to verify
  the target tag's `meiva-release/v1` certificate before advancing `channel/stable`.
- **No GitHub Release per cluster version.** A certified release is the annotated tag and the
  channel pointers, both of which travel by `git fetch --tags`; nothing in this repository reads a
  `v*` Release object. When the train packages a client, the unified `client-v<version>`
  release puts both installers and updater manifests under GitHub's `Latest` badge.
  Both clients read manifests through `/releases/latest/download/` and fetch binaries
  from the versioned release. See the [client release flow](../../../ui/app/docs/app.md#build-and-release)
  and the [cluster release decision](../../decisions/engineering/tooling/2026-11-07-cluster-releases-stay-git-only.md).
- **Release verification.** Dispatch `release-gate.yml` on `main` with `verify_only=true` to run
  the full release suite early with read-only permissions. The release gate can reuse a successful first
  attempt started in the preceding 24 hours when GitHub identifies it as this repository's
  `main` verify-only run of the reviewed workflow: a manual `verify_only` dispatch, or the run every push to `main` starts on its own (`Verify release tree <sha>`, read-only, one at a time with at most one queued). A release that starts while that push run is still going waits for it, at most 15 minutes, before deciding to run the matrix itself. The source and target must be on
  `main` and have the same Git tree. This binds their locks, test scope, local actions and
  pinned runner image to the evidence. A miss runs the same full suite in the release gate.
  The certificate still names the target commit and the issuing gate run, whose summary
  identifies the successful verification attempt when reused. Pull-request checks, nightly
  duration measurements and hotfix or other non-main targets follow their own verification paths.
- **Target resolution.** `scripts/host_ops/release/release_target.py:resolve_update_target`
  resolves a target from `--channel stable|latest` or an explicit preview `--track-branch
  <branch>` (the latest commit on `origin/<branch>`); any uncertified or tampered tag or channel
  pointer is refused.
- **Ancestry & train regression isolation.** `scripts/host_ops/release/base.py` verifies whether a
  target commit descends from a certified release tag (`git merge-base --is-ancestor`). When a
  scheduled Release Train batch uncovers a cross-PR regression between `channel/latest` and `main`
  `HEAD`, `scripts/host_ops/release/bisect_train.py` isolates the first bad commit in
  `ceil(log2(K))` steps inside a temporary detached worktree.
- **Historical milestone tags & `[project].version`.** Historical tags (`v0.2-eval-driven`,
  `v0.3-control-plane`, ...) are narrative markers and never satisfy release certification.
  `[project].version` in `pyproject.toml` remains only the wheel-install fallback for checkout-less
  runtimes and is decoupled from release tags.

Two axes, two questions: `YYYY.M.D+g<sha>` says *what is running*, `vYYYY.MM.DD.HHMMSS[-hfN]` +
`channel/{latest,stable}` says *what is certified and promoted*.

## Content compatibility

There are no package manifests: the dynamic plugin engine and its `meiva-plugin.json`
(`engines.meiva` / `requires_commit` gates) are retired. Skills and MCP servers carry no
version claim the host enforces. Built-in content (`meiva_builtins/`) ships in the same
commit as the kernel it targets, so a checkout is always self-consistent; third-party
skills and MCP servers are checked by the supply-chain scan (`meiva skill scan`), not by a
version range.

## No bump discipline

There is deliberately **no** "bump a version on content-facing merges" rule —
that was the rejected v2 proposal (a number nothing else maintains, enforced
by CI bookkeeping). The derived date advances by itself, and a first-class
human version, if one is wanted, is a separate release-process call, not a
dependency of this policy.
