# The ci.yml workflow

[`ci.yml`](workflows/ci.yml) gates ready pull requests with `PR CI result`.
The `classify` job runs the diff checks and a bounded Gitleaks scan, and
[decides which side a change touches](../scripts/ci/pull_requests/classify_paths.py).
A backend change selects backend checks, a frontend change selects frontend
checks, and documentation-only changes run neither. Changes to the CI
workflow or to its frontend cache wiring also run the frontend suite. Eligible test files can reuse a prior pass through the
[test cache gate](test-gate.md#test-result-cache). The macOS helper and host-mark smoke jobs run when
their paths change.

The nightly run of `main` owns whole-tree Ruff and BasedPyright and every
smoke job.

Backend execution evidence comes from [the CI test gate](test-gate.md).
The protected PR result includes the applicable backend and frontend
verdicts. GitGuardian is the separate required app check.

Parent: [.github](README.md).

## Frontend install hangs

All frozen frontend dependency installs across the workflows use
[`pnpm-install`](actions/pnpm-install/action.yml): the same frozen lockfile is
attempted twice, with a process-group deadline per attempt and a step-level
backstop. After each command exits, any remaining processes in its group are
logged and killed, including the successful-exit case: a child retaining stdout
can otherwise keep Docker exec's output stream open. No cache deletion,
dependency re-resolution, or package-manager upgrade is part of recovery.
A runner/container transport stall outside the process group still hits the
step backstop. The [failed-job rerun](workflows/ci-rerun.yml) retries failed jobs once when runner or artifact-service faults are identified.
