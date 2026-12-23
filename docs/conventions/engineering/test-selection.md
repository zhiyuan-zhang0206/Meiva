# Pull request test selection

Every ready PR runs a Linux job that checks its diff, scans the added commits
with Gitleaks, and validates the applicable changed files. Documentation-only
diffs run the diff and content checks without building the frontend or selecting
pytest. The vocabulary ratchet still guards Python and its baseline.

## One-hop selection

A PR selects a test file when at least one of these conditions holds.

- The diff edits the test itself.
- The test directly imports an edited module. Python uses AST imports, including
  relative imports. JavaScript and TypeScript use literal relative and `@/`
  imports in the frontend.
- The test is next to an edited file, either in the same directory or in its
  immediate `tests/` or `__tests__/` directory.

The selector uses the PR's merge diff and considers both names of a rename.
Deleted tests have no current file to run. An unchanged intermediary does not
pull in its callers' tests. Each selected test file runs once in its owning
environment. Frontend changes also run ESLint and project TypeScript checks.
An empty test selection is reported by the job's output.

## Broader pre-merge checks

[The PR path policy](../../../scripts/ci/pull_requests/classify_paths.py) lists the
shared schema and fixtures, gateway and history ownership, harness process and
wire contracts, Host lifecycle, and release and CI wiring paths. A match keeps the existing broader checks in front
of the merge. The backend selector uses both sides of the diff and follows
transitive imports, fixtures, declared data consumers, subprocess entry points
and package-local tests. Its bounded selections run across the existing static
and native lanes. An unbounded (`FULL`) selection runs the whole backend suite on
the pull request, and `backend (pytest + pyright)` fails when a job it needs was
skipped. The broader route also includes applicable host smoke and the
existing frontend checks when frontend paths change.

## Running the Node gateway tests on a pull request

When a broader bounded selection reaches a Node gateway test, the static matrix
runs all the gateway test files. The dedicated gateway job covers broader PRs
without a static matrix. `e2e gate` reports the applicable outcome.

## What verifies a merge

`PR CI result` collects the Linux diff checks and the applicable backend,
frontend and gateway results. GitGuardian remains a separate required check.
The full matrix runs nightly on `main`. A failed nightly run is fixed forward while the PR gate continues to
operate. GitHub Actions retries once when the failed jobs have identifiable
runner or artifact-service faults. Test, lint, and type failures await a fix.
