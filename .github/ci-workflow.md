# The ci.yml workflow

[`ci.yml`](workflows/ci.yml) gates ready pull requests with `PR CI result`.
The Linux job runs the diff checks, bounded Gitleaks scan, and short Python
work. Frontend tests and the broader backend checks run only when their paths
apply. See [CI test selection](test-selection.md) for the selection policy.

Pushes to main run full CI for the merged revision. That run owns whole-tree
type checks, full static and native pytest, frontend coverage, host smoke,
dependency auditing, and test-cache reporting. The separate Release gate
workflow owns release certification when enabled.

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

The two reported incidents were:

- [CI run 44536029204, attempt 1, e2e 4/4](https://github.com/zhiyuan-zhang0206/Meiva/actions/runs/44536029204/attempts/1):
  pnpm 11.9.0 printed `Done in 12.6s` at 2026-11-19T13:43:18+00:00, then
  remained in the install step until cancellation at 2026-11-19T14:22:21+00:00.
  The initial incident description named 3/4; the job API and logs identify 4/4.
- [Release gate run 44886023185, attempt 1, Backend static contracts 6/8](https://github.com/zhiyuan-zhang0206/Meiva/actions/runs/44886023185/attempts/1):
  `Done in 12.2s` at 2026-11-21T08:42:31+00:00, cancelled at
  2026-11-21T09:06:32+00:00. This incident belongs to release-gate.yml, not ci.yml.

The successful e2e 4/4 retry took 8.1s; static 2/8 in the second incident's
original attempt took 8.8s and advanced immediately. Both failures used the same
runner image, plain `pnpm install --frozen-lockfile`, and pnpm version as healthy
jobs.

A broader review sampled 400 completed CI runs from 2026-11-14 through 2026-11-21
(all attempts, using the Actions workflow-runs and attempt-jobs APIs): 4124 install
steps, including 18 cancelled after at least 300 seconds. All 18 were container
jobs (3591 install steps); host jobs had zero such hangs in 533 steps. Three
additional cancelled-job logs (136723470930, 134480775798, 135586180255) showed the
same Done-then-silence pattern. These figures describe the CI sample only; they
do not include the Release gate incident above. Of 4092 successful steps, p50 was
10s, p99 21s and maximum 70s; three inspected cold installs took 26-27s. The 120s
attempt deadline therefore allows headroom beyond the slowest observed success,
and two attempts plus their kill grace fit within the five-minute step cap.

The frontend has no root lifecycle/postinstall script. Its workspace uses the
hoisted linker, disables the global virtual store and automatic pre-run installs,
and denies the two listed native fallback builds. No lifecycle script or store
server appears in the reported failed logs. There is no process snapshot from the
cancelled runners: `Done` alone does not prove pnpm exited, and the logs cannot
distinguish a live Node handle, a descendant retaining output pipes, or a Docker
exec/runner transport stall. The container-only distribution supports investigating
output-pipe/transport behavior but does not establish a root cause. This is
bounded recovery with diagnostics, not a claimed root-cause fix.
