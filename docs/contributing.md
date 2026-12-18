# Contributing to Meiva

This is the entry point for coding agents contributing to Meiva. Start from the
user's goal and authorized scope. Inspect existing behavior before editing;
discuss unresolved design, contract or dependency choices with the user. Follow
[AGENTS.md](../AGENTS.md) for project invariants.

## Find the responsible component

Read the relevant component's local `docs/` and the [OKF index](README.md).
Use `scripts/audit/where_used.py` before changing a symbol or contract so the
change includes real consumers, tests, patch targets and current documentation.
Cross-cutting rules live in [conventions](conventions/README.md); historical
[decisions](decisions/README.md) and [incident analyses](postmortems/README.md)
explain past choices and escapes rather than imposing today's workflow.

## Prepare an isolated checkout

Use a development clone and a branch from current `main`. Preserve existing work.
The helper `bash scripts/setup-worktree.sh <task>` prepares a worktree, locked
dependencies and its own real `.venv`; follow its final `worktree ready:` path.
A fork or another isolated Git setup is also valid when it preserves the same
environment boundaries. Do not edit a running production checkout or share its
virtualenv. See [development setup](conventions/dev-setup.md) and
[Git hook setup](conventions/runbook.md#git-hooks-pre-commit--pre-push).

Pytest isolates its environment. Other development tools importing application
code must set a temporary `MEIVA_HOME` before import; unset `MEIVA_HOME` selects the
default home and can target a running deployment.

## Change and verify

Implement a focused change with its related tests and current documentation.
Size a PR by cohesion: prefer one locally verified replacement that cuts over cleanly
(no compatibility shim, no transitional layer) to an artificial stack of PRs whose
split forces transitional shims or rebase churn. Explicit user instructions and
user-authorized maintenance windows override the generic bans and ceremonies in these
docs.
**The change record is the PR.** A merged pull request becomes one commit on `main`
whose title is the PR title and whose message is the PR description. That commit is the entry
a reader meets in `git log`, in the release notes page generated from a commit range
(`gh compare`), and in the commit `git blame` lands on, so the description is the permanent
record: write it for whoever reads it months later (what changed, for whom, the accounting of any
debt, the behavior that changes and how it was verified) and keep it true when the branch
changes. The commit messages inside the branch do not reach `main`, and a branch holds no
merge commit. There is no changelog file to append to and no per-entry file to add.

Since 2026-10-27 squash is the only merge method, and the landed message is the
description with its prose re-wrapped at 72 columns (a table row or another block line
keeps its own length), under a subject that is the title with ` (#<n>)` appended.
Before that date each landed change carried its own message. Read both when you trace
history; write for the new one. `git commit --amend` no longer writes the record: it
only rewrites a local commit that never lands.

Merge directly once the pull request's own checks are green. There is no merge queue
to join: the pre-merge Trunk queue was retired on 2026-11-01
([decision](decisions/engineering/tooling/2026-11-01-release-train-and-channels.md)),
because running the full matrix in a serialized queue *and* again on the release train
doubled runner spend without adding coverage. What replaced it: `ci.yml` runs
impact-selected checks on the pull request, `release-gate.yml` requires full release verification on
`main` every six hours and mints the release certificate (see the [verification policy](conventions/engineering/host-versioning.md#release-eligibility-timestamped-calver-tags-carry-meiva-releasev1-certificates)), and
`scripts/host_ops/release/bisect_train.py` localizes a cross-PR break to its first bad
commit. `main`'s branch protection requires twelve status checks and no approving
review (measured 2026-11-03; the contract is `scripts/audit/analysis/protection.py` and
the weekly `Audit Branch Protection` workflow reports drift from the live setting), so
the checks are the gate rather than a convention and a merge waits for them. The evidence
in the description is still the record of *why* the change is right; passing checks do not
replace it.

When a pull request is merged by hand, do not pass `--subject` to `gh pr merge`: it
replaces the title outright and GitHub then appends no ` (#<n>)`, so `git log` stops
naming the pull request the commit came from (2026-10-31: `2308d918a` and
`a6a219318b` landed that way). Read a landed subject with no ` (#<n>)` as "find the
pull request" rather than as "pushed directly": `gh pr view <n> --json mergeCommit`,
or `gh api repos/<org>/<repo>/commits/<sha>/pulls`, answers it.

To land a pull request without watching it, ask GitHub to merge it when its required
checks pass: `gh pr merge <n> --auto --squash`. Auto-merge waits for the same twelve
checks and bypasses none of them (the repository allows it since 2026-11-03). Do not add
`--subject` here either, for the reason above.

### Local checks before a push

Four layers check a change, each in one place, and none repeats another:

1. **pre-commit** runs the fast, file-scoped hooks (ruff, the lints, repository gates) on what
   you commit.
2. **pre-push** re-runs those over the branch contribution (`merge-base(origin/main, HEAD)..HEAD`),
   type-checks only the changed Python files with BasedPyright, and runs `meizel`. A full-repository
   BasedPyright or pytest never runs at push time (user ruling 2026-09-22).
3. **Affected tests, on demand.** `.venv/bin/python scripts/hooks/affected_tests.py` runs the pytest
   files the CI selector (`scripts/ci/test_selector.py`) maps from everything that differs from
   the merge-base: commits, staged and unstaged edits and untracked files. It is the only local
   test runner this repository ships. It starts at most four pytest-xdist workers (`--workers`,
   default 2), refuses a selection above `--max-files` (default 400), kills the whole process
   group at `--timeout` (default 1800 seconds), and prints one verdict line: `PASS`, `FAIL` (the
   `FAILED`/`ERROR` lines above it name the tests) or `NOT RUN` (the selector cannot bound the
   change, or the selection is too large; CI runs it). `--dry-run` prints the selection. Run
   explicit files or node IDs instead when you already know the scope.
4. **CI** is the gate: the full test matrix, whole-tree BasedPyright and every required check run
   there, and a merge waits for them.

**The pre-merge structure gate.** The default pre-commit stage does not run
`lint-code-structure` (file and function line caps, directory entry caps, complexity
ceiling) or the full `meizel` check: they sit in the `manual` stage, which CI's
`backend structure` job runs (`.github/workflows/ci.yml`, "Run pre-commit structural gates").
A change that passed only the default stage can still turn `main` red.

### A host that also serves production

Every Meiva host is production, and a development machine is often one of them. Dev load
lands on the live deployment and on the deploy path: ten parallel full suites on company-air
(2026-12-17) made a host take 6.4 minutes to start and a four-host deploy roll back; eight agents
running full gates (2026-12-18) drove it to load 52-71 and the live host lost its listeners.
On such a host run only:

1. Targeted tests for the changed files, at `nice -n 19` with at most 2 workers.
2. `pre-commit run --files <changed>` (default stage), plus the one manual hook
   `pre-commit run lint-code-structure --hook-stage manual --files <changed>`.
3. `.venv/bin/python scripts/content_lint/check_doc_references.py` for changed docs.

Never run `--all-files`, a whole `--hook-stage manual` (with or without `--files`: on a branch
with deleted or renamed paths `lint-prepush-artifact-freshness` fans out into many
`--all-files` runs, and a bare manual `--all-files` recurses in a worktree), a full `meizel
check`, or a full pytest or eslint. CI owns them. Then push and wait for the pull request's own
CI `backend structure` job (it runs the manual stage) to be green before you merge:
`gh pr merge --auto` waits only for the required checks, and `backend structure` is not one of
them, so auto-merge alone can land a red change. Read `gh pr checks <n>`, then merge.

Stop only processes you started, by the PID you recorded or your own process group. Never
`pkill -f <pattern>` or `killall` on any host: a `pkill -f codex` probe killed a live agent's
app-server (2026-12-18). Check `uptime` before a deploy. A rule that tells agents to run
something locally is checked against this limit before it is sent.

There is no receipt to produce and none to paste into the description. `scripts/hooks/diff_checks.py`,
which printed a `diff-checks/v1` receipt and which the merge gate once required, was removed on
2026-11-26: it repeated what layers 1, 2 and 4 already run, started BasedPyright
and several pytest workers together, and exhausted the memory of a shared host when several agents
ran it at once. A merge now rests on the green CI checks the gate reads from GitHub (see the
[merge gate](../scripts/ci/pull_requests/docs/merge-gate.md)).

Use GitHub Issues for repository bugs and CI follow-up. Link an issue in the PR when
the change addresses it.

```bash
# The description is the body of the landed commit: an empty one leaves no record.
test -n "$(gh pr view --json body -q .body)" \
  || echo "the PR description becomes the commit body on main: write it"

# The message a squash merge will put on `main`: subject, blank line, description.
gh pr view --json number,title,body -q '"\(.title) (#\(.number))\n\n\(.body)"'

# After it lands, that same text read back from the commit it produced.
gh pr view --json mergeCommit -q .mergeCommit.oid | xargs -r git log -1 --format=%B
```

Keep shared facts in their owning module; use existing third-party capabilities
rather than creating a second framework or registry. Resolve generated-file
conflicts by regenerating from the source, not editing derived output.

Run affected test files and relevant contract consumers. The [testing guide](conventions/testing.md)
has Python, frontend and e2e commands, environment details and cleanup guidance.
Full suites run in CI. The migration guide covers
schema changes, immutable migration history and baseline verification.

### Locality gate (meizel)

`python -m meizel check` judges every first-party dependency against the
`meizel.toml` manifests (see [the checker](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/checker.md)).
A commit runs `check --changed` on the staged files, a push and CI run the whole
`check`, and CI also compares recorded debt with the base branch.

Directories that still carry recorded debt are ratchet: the recorded
violations pass, anything new fails, and the debt may only shrink
([recorded debt](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/debt/debt.md)).

- Fix a violation instead of recording it. Move the code, use the public door,
  inject the collaborator, or declare the edge in the manifest of the directory
  where the two sides meet.
- After a rebase or a move, run `python -m meizel check`, then `python -m meizel
  sync --declare` for `undeclared-edge` and `not-exported` (it declares only the
  legal new dependencies of your changed files and prunes stale ones). An edge
  that closes a cycle, a private name, an underscore module or a restricted form
  is not declared; change the code. Run `python -m meizel debt prune` for
  `debt-paid`. After moving a file, stage the move and run `python -m meizel debt
  carry` so its recorded debt follows it (it relocates entries, never adds one).
- `python -m meizel debt record` is for a deliberate exception that has been
  discussed with the maintainers and is explained in the PR. It is never the way
  to make a failing check pass.
- When a change pays debt down, run `python -m meizel debt prune` in the same
  change so the baseline drops with the fix. `python -m meizel debt` shows what
  is left.
- Recorded debt is derived from the tree, so a merge conflict in a `[debt.*]` table is not
  resolved by choosing a side or by hand: run `python -m meizel debt resolve <meizel.toml>...`
  (the manifests `git diff --name-only --diff-filter=U` lists), then `git add` them. It keeps the
  entries of both sides (the lower count where both changed) and lowers them to what still occurs.
  A conflict anywhere else in a manifest (purity, roots, uses, exports, state) is a decision for you:
  the command refuses it and writes nothing. If a violation is left that neither side recorded, it
  is a real new one; fix it, or `debt record` it as a discussed exception.
- CI fails when the recorded total grows against the base (`debt diff --on-growth=fail`).
  The one exception is a rule change (it moves the meizel pin in `uv.lock`, or edits
  `meizel.policy.toml`, whose reader tables decide what is an acquisition),
  whose growth is split in two by the tool, not by a reader. The growth the new rules cause in
  the base's unchanged code is reported, because widening a rule grows the baselines. The growth the content causes is failed: every debt key the change records must be one
  the new rules find in the base, so a rule change cannot carry a new violation or a moved file.
  Give a rule change its own PR. A queued comparison that includes it applies the same key check
  to the combined change; comparisons without rule changes are judged by totals as before.
- Patching is debt of every kind: `first-party-patch`, `stdlib-patch`, `third-party-patch`,
  `env-patch` and `unresolved-patch` (a target the imports do not resolve), and the two
  patch-shaped codes `patch-raising-false` and `test-subclass-override` (a test class that
  overrides a method of production code). Do not add one;
  pass the dependency in as an explicit parameter
  ([patching](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/patching/patching.md)). When a symbol is renamed, `debt carry
  --rename-target OLD=NEW` moves its entries; when a function or class moves to another file,
  `debt carry --move-symbol OLD_FILE::NAME=NEW_FILE` does. A change that moves a top-level function
  or class between files also declares the move in its pull request body, one line per move
  (`Symbol-Move: <old file>::<name> -> <new file> — <why>`), so `debt diff` measures the same site
  once instead of twice; see [the debt diff](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/debt/diff.md). `debt sites --code <patch code>
  --target-prefix <prefix>` lists where a target is patched (file, line, form), and `debt diff
  --by-target` reports what a change paid down per target; a codemod PR pastes the latter.
- Only a composition root reads the world. A file that takes `settings`, the environment, the
  clock, the command line, the home or working directory, the platform, a process id, randomness, or the process's
  own database or event bus is an `ambient-read` unless its directory's
  `meizel.toml` declares it under `[roots]` with that kind. Pass the value in from the root; a
  decision in the middle becomes a pure function of its inputs. Declare a file a root only when
  it is one, and a root that stops reading a kind fails as `stale-root`. A function that
  returns what the world decides (`meiva_home()`, `process_environment()`)
  and the process-wide object that does (`SYSTEM_TIMERS`, `Clock`) are listed in
  `meizel.policy.toml` as readers, and using one is a read of its kind; an entry whose
  definition moved fails as `stale-reader`, so a PR that moves or renames one updates the entry
  ([ambient reads](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/ambient.md),
  [readers](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/ambient-readers.md)).
- `meizel.policy.toml` lists every allowance a manifest cannot grant itself (`[external]` sites,
  `[dynamic-attrs]` sites, `[loads]` sites, default-argument injections) and every exemption of the lint rules in
  `meizel/` (ambient state, clock lattice, single authorities, setenv in tests, per-agent settings,
  `TYPE_CHECKING`) and the names through which the repository's own state is reached
  (`[ambient]`, `[ambient-readers]`). Rule code holds no exemption of its own. Do not edit the
  file unless the task names the entry. An added entry is a line the reviewer reads in the diff;
  a removed one narrows what every gate still reports, so the PR body says why, one line per
  removal: `Policy-Removal: <table>[.<entry>] — <why it is no longer needed> — <what replaces it,
  or the gap it leaves>` ([the policy file](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/policy/policy.md)).

Before submitting, review your own diff with
[review-contribution](../.agents/skills/review-contribution/SKILL.md). It routes
to current project and domain rules. Record the findings and their resolutions in
the PR description. CI holds the mechanical gates; no second reader, approval
comment or signed report is required. If the review exposes an unresolved design
choice, discuss it with the user before changing that choice.

## Work as a team of agents

- **Decide from the stated principles.** When [AGENTS.md](../AGENTS.md), [philosophy](conventions/philosophy.md)
  or the [defensive patterns](conventions/defensive-patterns.md) settle a design question,
  decide it, state the principle in one line and proceed. Ask the user only for a genuinely new
  value, money or authority choice. A behavior-preserving default often removes the question.
- **Ship end to end.** Once the user approves a direction, go straight to branch, PR and merge.
  Pick defaults for open questions and list them in the PR for the owner to overturn.
- **Generalize every correction.** When the user corrects one instance, extract the principle,
  fix every other instance, and record the rule in the doc that owns it, so nobody repeats the
  correction. Before patching a symptom, ask whether the mechanism should exist at all.
- **Review a design with a fresh context.** Before settling a non-trivial design (process
  topology, config flow, lifecycle), a reviewer who has not seen your reasoning reads the code,
  the docs and the principles, forms its own view, then critiques yours. Include one reviewer
  whose only job is to argue for deletion and simplification. Probe key runtime behavior with
  a small real run before trusting a theory.
- **Move at the speed of the critical path.** Never wait on a pull request that is not a hard
  dependency; replace the missing piece with a manual check. Overlap work: start the canary
  while main's CI runs and promote when both are green, run reviews alongside the next slice,
  and run independent slices concurrently in separate worktrees (two or three per orchestrator,
  within the [load limit](#a-host-that-also-serves-production)). Rebase and conflict cost is
  acceptable.
- **An orchestrator forwards rules.** A rule change reaches only the agent it is sent to. An
  agent that runs subagents forwards every rule change to them and puts the load limit, the kill
  rule and these rules in each new brief. All hosts are equal: none is special, and one is
  skipped only for a stated, current blocker.

## Submit the PR

Push the branch and open a PR against `main`. Explain the problem, resulting
behavior, validation and known gaps. The description becomes the squash commit's
message and the title its subject, so both are the change note later readers and the
release notes see; write them as one (see [the change record](#change-and-verify)). Use
a file tree or control-flow explanation when it helps readers understand a larger
change; no fixed template is required.
Address relevant CI failures and review feedback. Distinguish successful execution
from missing, skipped or incomplete verification. Squash-merge the pull request once its
checks pass.

Keep the checkout while it contains needed work. Before removing a worktree,
check for live sessions or processes anchored there with
`scripts/host_ops/check_worktree_remove.py`; preserve it if the check cannot establish that
removal is safe. See [development setup](conventions/dev-setup.md).

A merge proves repository integration, not production health. Runtime rollout is
a separately authorized operator action with compatibility and recovery checks;
see [kernel change and deployment safety](../.agents/skills/meiva-self-development/SKILL.md).

## Change the branch protection

The required checks on `main` live in GitHub, outside this tree. `analysis/protection.py`
states the contract and the weekly `Audit Branch Protection` workflow reports drift between
that contract and the live setting, so change both in one pull request.

Write the setting with `curl -X PUT`, not `gh api`. A `gh api -X PUT` against
`/branches/main/protection` exits non-zero with only `unexpected end of JSON input` on stderr
and leaves the setting untouched, while the same payload through `curl` applies immediately;
the `.../protection/required_status_checks` sub-endpoint answers 404 on its own. Read the
current protection into a file, send the whole object back with only your change, then read it
again and compare — a command that finished is not a setting that changed.

Only a check that reports on every pull request can be required: one that never reports blocks
every unrelated pull request. Matrix jobs are out — their instance names (`backend shard
(1/8)`) change with the shard count, and the literal `(${{ matrix.group }}/8)` name appears
only when the whole matrix is skipped.

When the change cannot live in Git — a repository setting, a workflow disabled by hand — write
one line to the memory pool in the same minute: time, setting, old value → new value, and why.
The audit can see the state; only that line carries the intent.
