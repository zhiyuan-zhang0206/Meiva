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
A branch name must start with `dev/`, because the public repository accepts only that
prefix for new branches. The helper names the branch `dev/meiva-<task>`; rename one made
another way with `git branch -m dev/<name>` before pushing.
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
because running the full matrix in a serialized queue and again after merge
duplicated execution. The [CI workflow](../.github/ci-workflow.md)
describes the pre-merge gate. GitHub requires `PR CI result` and GitGuardian on
`main`. No CI run follows the merge: the nightly run on `main` adds the whole-tree
checks, and failures are fixed forward.
The evidence
in the description is still the record of *why* the change is right; passing checks do not
replace it.

When a pull request is merged by hand, do not pass `--subject` to `gh pr merge`: it
replaces the title outright and GitHub then appends no ` (#<n>)`, so `git log` stops
naming the pull request the commit came from. Read a landed subject with no ` (#<n>)` as "find the
pull request" rather than as "pushed directly": `gh pr view <n> --json mergeCommit`,
or `gh api repos/<org>/<repo>/commits/<sha>/pulls`, answers it.

To land a pull request without watching it, ask GitHub to merge it when its required
checks pass: `gh pr merge <n> --auto --squash`. Auto-merge waits for the same required
checks and bypasses none of them (the repository allows it since 2026-11-03). Do not add
`--subject` here either, for the reason above.

### Local checks before a push

1. **pre-commit** runs fast checks such as Ruff, file hygiene and secret scanning on staged files.
2. **pre-push** runs repository lints, including `lint-code-structure`, and
   [`meizel check --changed`](#locality-gate-meizel) on matching files. BasedPyright checks
   Python files changed in `merge-base(origin/main, HEAD)..HEAD`.
3. **Tests, hand-picked.** Run the test files or node IDs that cover what you changed; see
   [testing](conventions/testing.md).
4. **CI** runs the required PR checks and every test of the sides you changed. Whole-tree
   BasedPyright runs nightly on `main`.

**The pre-merge structure gate.** For backend changes, the `backend structure` job in
[CI](../.github/workflows/ci.yml) runs structural hooks from the default and `manual`
stages. CI runs the full dependency check separately in `locality`, including for
PRs that change only `ui/web`.

### A host that also serves production

Every Meiva host is production, and a development machine is often one of them. Dev load
lands on the live deployment and on the deploy path: parallel full test suites or gates from
several agents on one host can slow host startup, roll back a multi-host deploy and cost the live
host its listeners.
On such a host run only:

1. The few test files you pick by hand for the change, at `nice -n 19` and `-n 0`, after `uptime`
   shows a one-minute load below the core count. Agents that share a machine take turns.
2. `pre-commit run --files <changed>` (default stage), plus the one manual hook
   `pre-commit run lint-code-structure --hook-stage manual --files <changed>`.
3. `.venv/bin/python scripts/content_lint/check_doc_references.py` for changed docs.

Leave `--all-files`, the whole `manual` stage and full runs of `meizel check`, pytest and
ESLint to CI. Even with `--files`, the manual stage includes `prepush-branch-checks`,
which dispatches an all-files run. After pushing, use `gh pr checks <n>` to verify the
PR's checks before merging. For backend changes, `PR CI result` requires the backend
job to pass, which in turn requires `backend structure`.

Stop only processes you started, by the PID you recorded or your own process group. Never
`pkill -f <pattern>` or `killall` on any host: a pattern match can kill a live agent's
process. Check `uptime` before a deploy. A rule that tells agents to run
something locally is checked against this limit before it is sent.

There is no receipt to produce and none to paste into the description: a merge rests on the green
CI checks.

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
has Python and frontend commands, environment details and cleanup guidance.
Full suites run in CI. The [schema transition guide](conventions/data/schema-transitions.md)
describes fresh database schemas and one-off maintenance procedures.

### Locality gate (meizel)

`python -m meizel check` judges every first-party dependency against the
`meizel.toml` manifests (see [the checker](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/checker.md)).
The [hook configuration](../.pre-commit-config.yaml) starts checking locality at pre-push.

- **Pre-push** runs `meizel-check-changed` for Python, shell, TOML and YAML files.
  `meizel check --changed` checks facts from the selected files, every manifest
  and the global role lists.
- **Manual** runs `meizel-check-changed` and adds
  [`meizel-check-full`](../scripts/hooks/prepush-meizel.sh). This second hook
  checks the full graph when the branch changes Python files or a `meizel.toml`,
  including deletions and renames. For other shell, TOML or YAML changes it uses
  `--changed`. It skips branches with no matching changes.
- **CI** runs `meizel check` on the whole tree in `locality` for every non-draft PR
  and compares recorded debt with the base using `meizel debt diff --on-growth=fail`.

Directories that still carry recorded debt are ratchet: the recorded
violations pass, anything new fails, and the debt may only shrink
([recorded debt](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/debt/debt.md)).

- Fix a violation instead of recording it. Move the code, use the public door,
  inject the collaborator, or declare the edge in the manifest of the directory
  where the two sides meet.
- After a rebase or a move, check the full graph with `python -m meizel check`
  (use CI on [production hosts](#a-host-that-also-serves-production)), then run `python -m meizel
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
- Only a composition root reads the world. A file that takes the environment, the clock, the
  command line, the home or working directory, the platform, a process id, randomness, or a
  repository-owned state kind declared in `[ambient]` is an `ambient-read` unless its directory's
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
  `scripts/rules/` (ambient state, clock lattice, single authorities, setenv in tests, per-agent settings,
  `TYPE_CHECKING`) and the names through which the repository's own state is reached
  (`[ambient]`, `[ambient-readers]`). Rule code holds no exemption of its own. Do not edit the
  file unless the task names the entry. An added entry is a line the reviewer reads in the diff;
  a removed one narrows what every gate still reports, so the PR body says why
  ([the policy file](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/policy/policy.md)).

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
  dependency; replace the missing piece with a manual check. Run reviews alongside the next slice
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
a separately authorized user action with compatibility and recovery checks;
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
(1/3)`) change with the shard count, and the literal `(${{ matrix.group }}/3)` name appears
only when the whole matrix is skipped.

When the change cannot live in Git — a repository setting, a workflow disabled by hand — write
one line to the memory pool in the same minute: time, setting, old value → new value, and why.
The audit can see the state; only that line carries the intent.
