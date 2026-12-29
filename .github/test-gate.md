# CI test gate and executed-test counts

## The gate

Structure lint runs for every eligible change class, including documentation and
frontend-only diffs. Its non-success result reaches the required
`backend (pytest + pyright)` check even when no backend suite was requested;
the verifier then fails. A
non-backend diff with successful structure retains the skipped backend check.
Draft eligibility and the frontend/backend side selection remain owned by `classify`.

The independent `backend-static-tests` job owns static pytest execution (5 shards
of the whole static population) and its
JUnit and counts artifacts. It uses the same static population and
process guards without installing the native toolchain. The required backend
aggregator rejects its failure, cancellation or unexpected skip alongside the
native/type job; non-backend changes retain their existing admission policy.

Backend shards, the serial timing-sensitive bucket and
frontend Vitest propagate their native test command's final
exit status. No external quarantine service or repository secrets change that
verdict.

The `require-test-gate` composite action also validates each required JUnit
report, including after a native failure: missing or malformed reports, a wrong
root, no executed tests, or recorded failures/errors cannot read green. It prints
the failing test identities. Backend retries validate the final attempt; earlier
reports and the attempt-1 failure log remain available as evidence. Only the
explicitly optional backend/frontend serial buckets permit empty reports. A
backend serial pytest exit 5 is admitted only for that empty bucket; valid,
failure-free JUnit evidence is still required.

`tests/ci/test_backend_test_gate.py` exercises native failures, false-success
reports, missing or malformed evidence, optional empty buckets and retry reports,
and reproduces a crashed pytest and a zero-execution pytest. Forks, Dependabot
and canonical runs use the same test verdict.

## Test cache shadow mode

The pytest and Vitest shadow plans run alongside the required test jobs. The
required jobs continue to run their whole suites and validate their original
JUnit reports. The shadow report jobs wait for their plans and runner
artifacts, then summarize hit rate, proposed skips that failed, and estimated
testcase time saved. Testcase time sums durations across workers.

Each v2 plan uses the runner's collected inventory, dependency lock and runtime
versions. Evidence from the test job binds its actual invocation, before and
after source snapshots, exit code and unchanged JUnit bytes. The report checks
the evidence in strict mode before recording or exporting passes. The Python
report waits for five shards because pytest-split can spread one file over
different shards. The Vitest report uses the main configuration's JUnit; the
serial flaky suite retains its own gate.

The Actions cache restores the current ref first and can fall back to main.
The v2 namespace isolates these snapshots from v1. PR snapshots stay scoped to
their merge ref.

## Executed-test counts

The same step counts the tests from the JUnit report pytest already wrote
(`scripts/ci/shard_counts.py`), per `tests/` directory, into the job log and
summary. The informational `backend test counts (all shards)` job adds the 3
shards, the flaky bucket and the 5 static shards up and prints the difference against the previous
full run's total: the newest successful `workflow_dispatch` run of `ci.yml` on
`main` that carries the `test-count-baseline` artifact (a merge to `main` runs no CI), so a moved
test that fell out of the suite shows as a changed count.
It is not required and cannot fail the run.

### Leak-guard findings

The root leak guard ([Test Leak Guard — Root Plugin](../tests/docs/test-leak-guard/test-leak-guard.md)) writes each finding as a JUnit property of the test that leaked. The same shard step carries them into `shard-counts-N.json` (`leaks`, `notes`, `faults`; absent when there are none), and the counts job reports the whole run from that one job, so a leak is read without pulling any shard log: the job summary, one `leak guard` annotation of at most 40 lines (one line per file, kind and thing leaked), and the `test-leak-report` artifact with the full list.

```bash
gh api repos/OWNER/REPO/check-runs/JOB_ID/annotations --jq '.[]|select(.title|startswith("leak guard"))|.message'
gh run download RUN_ID --repo OWNER/REPO --name test-leak-report
```

The check-run API does not expose the Actions job summary, which is why the digest is an annotation. Nothing here can fail a run: a fault of the guard is a `GUARD FAULT` line (and a property), a fault of the report one `leak guard (report fault)` annotation, and the step and the job are `continue-on-error`.

## Key dependencies

- [.github](README.md) — parent overview and the CI job definitions.
- [Scripts](../scripts/docs/scripts.md) — the counting script.
