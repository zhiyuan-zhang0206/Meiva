# Testing Meiva changes

Run tests from a development checkout, separate from any running deployment.
Select affected test files and their contract consumers; a changed `base/` module
can break assertions in host, ops or service tests. Use
`.venv/bin/python scripts/audit/where_used.py <module-or-symbol>` to find them.
Full backend, frontend and e2e verification runs in CI.
Before merging, follow the [pre-merge structure gate](../contributing.md#local-checks-before-a-push):
targeted local checks, then a green `backend structure` job on the pull request. Never run the
full-repository gates on a machine that also serves production.

## Environment

Use the checkout's own real `.venv`, not a symlink to another environment.
`bash scripts/setup-worktree.sh <task>` prepares an isolated checkout with locked
Python and frontend dependencies. Install shared Git hooks from a stable
checkout; see the [hook runbook](runbook.md#git-hooks-pre-commit--pre-push).

For manual dependency operations, discard inherited `VIRTUAL_ENV` and run the
editable-install guard before syncing:

```bash
env -u VIRTUAL_ENV python scripts/host_ops/guard_editable_venv.py .
env -u VIRTUAL_ENV uv sync --frozen
```

Pytest isolates its home. State is SQLite (WAL): a test that needs a database
opens one under its own `tmp_path` home, so there is no database server to start
and nothing to clean up beyond the temporary directory. Resource paths and per-test
cleanup belong to function fixtures; the session holds only requested resources and
configuration values. Other development
tools that import application code must set a temporary `MEIVA_HOME` before doing
so; unset `MEIVA_HOME` selects `~/.meiva`, which can be a running deployment.
See [development setup](dev-setup.md#development-in-a-worktree).

## Python

Look at `uptime` first. When the one-minute load is near the core count, do other work and run
the tests later. By default run only the few test files you pick by hand because they test the
change directly, one heavy command at a time across every agent on the machine; CI runs the rest:

```bash
.venv/bin/pytest -n 0 <hand-picked-test-files-or-node-ids>
```

When a wider local run is worth its load, for example to reproduce a CI failure, run what the CI
selector maps from your branch's changes (commits, edits and untracked files since the merge-base
with `origin/main`): `.venv/bin/python scripts/hooks/affected_tests.py`. It
bounds workers and wall time and never runs the whole suite; see
[contributing](../contributing.md#local-checks-before-a-push).

For the owned audit, content lint, lint, structure, CI, path and PTY screen
unit contracts, run
`.venv/bin/pytest --test-environment=static`. This scoped process accepts its component directories, descendant paths
and node IDs; other tests keep the default environment. CI runs it in the required
backend static job and excludes the same paths from native shards. See [fixture environments](../../tests/fixtures/docs/static-environment.md).

Check changed Python files with BasedPyright:

```bash
git diff --name-only --diff-filter=ACMR -z origin/main...HEAD -- '*.py' \
  | xargs -0 -r .venv/bin/basedpyright
```

`pyproject.toml` owns the type-checking ladder. Production code in `base`,
`meiva`, `meiva_harness`, `meiva_meta_harness` and `meiva_builtins` enforces the
unknown/missing-type rules as errors.
Package test directories retain their generated two-rule standard; the
web integration skill environments preserve their sibling import paths and
the production rules. Explicit `Any` remains allowed for existing dynamic
payloads, so passing this ladder is not proof of complete runtime validation.
For an incompletely typed dependency, describe the callable surface actually
used rather than casting its entire module or receiver to `Any`.

The `tool.pytest.ini_options.testpaths` configuration in `pyproject.toml` owns
the test host directories. The CI selector, generated pyright test environments
and fixture-scope lint read that configuration rather than separate directory lists.
Use `tests` or `<host>/**/tests`; regenerate pyright environments after changing
the configured hosts or their tracked test directories.

Pytest paths are grouped by directory by the collection guard: collecting the
same directory twice can hide its conftest fixtures. Python children started
with `-I` ignore `PYTHONPATH`; cross-process tests need this checkout's own
editable environment. For native lifecycle behavior, use the release interpreter
build and exercise cleanup as well as startup.

### Platform-dependent tests

A test reports on the code, not on the machine that runs it. `Host` is the port
that makes this possible: production code branches on `host.platform` and
resolves programs through `host.which`, so a test builds the host it wants with
`fake_host` (`meiva_meta_harness/host/system/tests/fake_commands.py`) and asserts one result
everywhere — a macOS host takes the launchctl rows even while the test process
runs on Linux.

A test must not read the process's own platform (`sys.platform`,
`Host.system()`, `Platform.current()`) or the ambient PATH (`shutil.which(name)`
with no `path=`) to decide what to assert: that verdict flips between a CI
runner and a developer's macOS, which is a false positive nobody can debug from
the failing side. Inject a fake `Host` instead.

When the subject itself exists on one host only — launchd, TCC, codesign,
swiftc — the test declares it:

```python
@pytest.mark.requires_host("darwin")
def test_the_helper_is_signed() -> None:
    ...
```

`tests/fixtures/host_platform.py` turns the marker into a skip on every other
host with one consistent reason; `--collect-only` still lists the test, and a CI
lane must run it on the named host (a skip with no lane is how a broken test
disappears). `scripts/structure/platform_lane_coverage.py` holds that promise:
`scripts/structure/platform_lanes.toml` declares each lane by the `host` it runs
on, the `ci_job` that runs it, and whether it selects the whole suite or
`-m requires_host`, and a declaration no lane covers fails with its own name. A
lane whose job is missing, lands on another host, or carries
`continue-on-error` (it runs the tests and judges none of them) covers nothing;
the gaps that predate the lanes are listed in `UNRUN_ALLOWED` in that module and
the tuple only shrinks - it is empty now that both hosts have a lane. A `marked`
lane must also run `-m requires_host` in a `run` step: a job that ran the whole
suite instead would satisfy every other check while testing a set the registry
does not describe, and the gate reads the workflow's steps to refuse it.

Two lanes hold the promise today, one per host: the Linux shards run the whole
suite, and `host-marks` (`macos-15`) runs `-m requires_host` so the darwin
declarations execute somewhere. That job censuses the selection before it runs
(`scripts/ci/host_marks_census.py`, uploaded as the `host-marks-census`
artifact) and fails on an empty selection, because a green lane that collected
nothing reads exactly like a green lane that ran everything. The marker is for
that case only: "this test is about the host", never "this test is hard to port".

Every skip in the tree is counted, whatever asks for it — `@pytest.mark.skipif`,
`@pytest.mark.skip`, `pytest.skip(...)`, `pytest.importorskip(...)`.
`scripts/structure/skip_sites.py` holds the number (`TEST_SKIP_SITES_ALLOWED`) and the
sites it counts; a run that adds one fails there and prints the new file, line and
predicate. The number only shrinks: it is a budget, not a whitelist, so a skip
whose predicate the tree has never used still fails, and the report names it
instead of asking a reader to diff the tree. Regenerate both blocks with
`.venv/bin/python -m scripts.structure.skip_sites --write-baseline` after
removing a skip.

### Test doubles that keep their bookkeeping untyped

A double that stands in for an external program — the fake `ssh` a window runs
from `PATH`, a stand-in daemon that speaks a service's protocol — may keep its
own bookkeeping as `dict[str, Any]`. That state is not a format production
reads: it is the double's model of a machine, and typing the model is
re-implementing the program being imitated. Three conditions hold it honest:

1. It is a program-level double — a child process or a peer over a socket — not
   a helper function a test calls.
2. The file head declares the state in a `meiva:note`: every field, its type and
   its meaning, and a rename changes the note in the same edit. Where a producer
   module writes the same state, the note names it.
3. The file's untyped-site count only decreases. A new double of this kind needs
   the approval of the authority of the type-checking ladder, recorded in the pull
   request that adds it.

This exemption covers nothing else. An ordinary test that reads an external
format — rendered YAML, another tool's JSON, a plugin's output — writes the
model it needs: there the `Any` says "nobody wrote the type", not "the type is
unknowable".

## Frontend

From `ui/web`, run the affected tests and eslint, then check generated Next.js
routes and types after the last UI edit:

```bash
pnpm exec vitest related --run --config tests/vitest.config.mts <changed-source-files>
pnpm exec eslint <changed-files>
pnpm exec next typegen
pnpm exec tsc --noEmit
```

Use `pnpm exec vitest run --config tests/vitest.config.mts <selected-test-files>` when selecting test files directly.
Regenerate OpenAPI and frontend types with `bash scripts/codegen/codegen-types.sh` from
the repository root; do not hand-edit generated output.

## End-to-end

The [Node gateway process tests](../../tests/integration/browser_http/) exercise real HTTP
requests against isolated host processes. Match verification
to observable effects: re-read actual state rather than trusting an agent's
success report. A regression test should fail when its target defect is restored;
a deliberately inverted assertion alone does not demonstrate that property.

## A bug a person had to find

It becomes a test, and the test's failure message says what it protects, why, and
what breaks, so that a reader who has only that output can fix the cause. If an
existing check would have caught it and simply was not run, run it (the selector
`scripts/ci/test_selector.py` maps a change to its tests) instead of adding a
second test.

## Checks and evidence

Commit hooks check changed files; pre-push hooks also check the branch diff,
imports, types and generated-artifact freshness. The branch-diff re-run executes
in a throwaway checkout of HEAD, so a fixing hook never rewrites your working
tree and only failures that survive against HEAD's own text count (see
[the decision](../decisions/engineering/tooling/2026-10-17-branch-diff-scratch-checkout.md)).
Pull requests run the [one-hop test gate](engineering/test-selection.md) on changed
tests, direct importers, and neighboring test directories. The explicit shared
schema and fixtures, gateway and history ownership, host lifecycle, and release
wiring paths retain broader pre-merge checks. Documentation-only changes run
diff and content checks. The required `PR CI result` and GitGuardian checks decide
admission. The full matrix runs on the merged revision of `main` and a red
result is fixed forward. Full suites remain CI-only on shared development hosts.

The generated HTTP OpenAPI schema and TypeScript declarations have no runtime
Vitest imports. Their changes retain project typechecking, codegen freshness and
known filesystem consumers; runtime source edits still use related-test selection.

Record the tested revision and relevant commands/results. A missing workflow,
empty test collection or skipped affected check is not successful verification.

## Throwaway homes and cleanup

A test or script that needs state creates a temporary home
(`export MEIVA_HOME="$(mktemp -d)"`, or pytest's `tmp_path`) and removes it
afterwards; its `state/host.db` and `state/agents/<uuid>/agent.db` are plain files
there. Interrupted test processes can leave detached child processes (hosts, browsers,
dev servers). Identify the exact temporary home and the process's authority before
acting; do not identify an orphan merely by age, process name or parent PID. Never use a
bare filename substring with `pkill -f`: it can match production too. Prefer exact PIDs
and inspect the full command line and process identity before cleanup. Stop only processes
you started, by recorded PID or your own process group; a probe that launches a CLI records
its PIDs and cleans up by them. Never `killall` (see
[a host that also serves production](../contributing.md#a-host-that-also-serves-production)). Preserve a
checkout while live processes or sessions are anchored there.
