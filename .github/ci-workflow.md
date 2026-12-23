# The ci.yml workflow

[`ci.yml`](workflows/ci.yml) gates ready pull requests with `PR CI result`.
The Linux job runs the diff checks, bounded Gitleaks scan, and short Python
work. Frontend tests and the broader backend checks run only when their paths
apply. See [CI test selection](test-selection.md) for the selection policy.

The nightly run of `main` owns whole-tree type checks, full static and native
pytest, frontend coverage and host smoke.

Backend execution and coverage evidence come from [the CI test gate](test-gate.md).
The protected PR result includes the applicable frontend and Node gateway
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
