# Fleet update over SSH

`meiva update run` updates a networked source-mode cluster over key-based SSH
in one invocation: `down` stops every host and switches its checkout to NEW,
then `up` starts the cluster and proves it. The separate `down` and `up`
commands remain for intermediate manual work and recovery. The operator-facing procedure is
the runbook
([updating a networked cluster in source mode](../../docs/conventions/runbook.md#updating-a-networked-cluster-in-source-mode));
this node owns the code-side order, and the window's guards are
[Fleet update window guarantees](fleet-update-window/fleet-update-window.md).
The halves are idempotent: after a failure, fix the cause and rerun the failed
half. `run` accepts both halves' options, resolves the target channel (`latest` by default, or `stable` / `--track-branch`) and uses one log.
Only the gateway is essential to a window ([One runner never strands the cluster](#one-runner-never-strands-the-cluster));
a failed gateway `down` never enters `up`. A failed `up`
does not require repeating `down`. Its
shape is [Fleet update structure](../fleet_update/docs/structure.md).

## Every choice is an explicit argument

Every lifecycle choice is a required flag, all of them listed together when missing or
conflicting and refused before any host is touched; target selection is verified locally
before any SSH. The flags, their modes and the forwarded stop and start choices are
[Fleet update choices](fleet-update-choices.md).

## The down half, in order

1. Preflight all listed hosts in parallel. OLD (the one commit every host shares that is not
   NEW) only feeds the `.python-version` refusal.
2. Fetch NEW (updating `refs/fleet-update/target` to NEW) and probe helper facts on the gateway
   first, then across all runners in parallel, so runners whose `origin` is the gateway's
   checkout can fetch NEW from it and any host that cannot get NEW is found before anything stops.
3. NEW's offline `meiva schedules verify` over the gateway's stored schedule
   table — a red or an unevaluable check refuses `down` before any stop.
4. Pre-stage NEW across every host in parallel while the cluster is still serving:
   warm changed Python wheels (`uv.lock` or `.python-version`, seeded from `$S/.venv`
   via APFS CoW clone on macOS, with `UV_HTTP_TIMEOUT` defaulted to 120s) and `pnpm`
   store entries (lockfile, workspace configuration or patch changes) in a temporary
   directory from NEW’s Git objects, including optional workspace configuration and
   patches when NEW contains them. Archive/extraction errors abort preparation;
   pnpm fetch uses an isolated linker only in this temporary cache directory
   (the application retains its configured linker), succeeds silently and prints
   captured stdout/stderr on failure — failing fast if
   either cache warm exits non-zero — and converge external agent harness CLIs
   (`claude`, `codex`, `agy`, `dsh`) on `agent-runner` hosts so neither `switch` nor
   `meiva start` spends the outage downloading packages or harness binaries. On a gateway
   host it also builds NEW's frontend while the cluster serves, when only `ui/web` source
   changed ([frontend prebuild](#frontend-prebuild)).
5. Open the window's Grafana silence on the gateway host.
6. `meiva stop --yes` with the operator's flags across all runners in parallel,
   waiting for every in-flight runner stop to finish before stopping the gateway
   (which also gets `--keep-infra` or `--stop-infra`). A stop must exit 0 and leave
   a completed stop in the host's journal; a failure prints the retry step and brings back, with the
   operator's start selection, the hosts this run already stopped
   ([The failed-stop recovery](fleet-update-window/failed-stop-recovery.md)).
7. Switch every checkout in parallel: check out NEW detached, repair legacy read-only
   `.venv` directories (early converge passes left them 0555, which `uv sync`
   cannot write through), `uv sync --frozen --compile-bytecode --reinstall-package meiva`, then require a clean tree. The
   check shows a dirty tree and never cleans it: untracked files are the
   operator's to move (not delete), never the update's.

## Frontend prebuild

`next build` takes ~30 s, and `meiva start` ran it inside the outage whenever `ui/web` changed.
Prestage now builds NEW's frontend beforehand on a host that serves one (gateway role), but only
when `ui/web` changed and every input the staged tree borrows from the serving checkout is
unchanged: `ui/web/package.json`, `pnpm-lock.yaml`, `pnpm-workspace.yaml`, `scripts/patches`
(the serving `node_modules` is copied for the build), and `uv.lock` / `.python-version` (NEW's
Python runs on the serving venv). It checks NEW out as a git worktree at `$MEIVA_HOME/frontend-prebuild`,
copies the serving `node_modules` (a real copy: Turbopack rejects a symlinked one) and the warm
`.next/cache`, and builds with the host's own `NEXT_PUBLIC_*` values
(`services.supervision.roster.frontend_prebuild`). The `switch` then moves the finished `.next` into
`ui/web/` right after the checkout (one rename on the same filesystem), and `meiva start`'s
`frontend_build ensure` finds `.next/meiva-build-key` current and skips the build.

The prebuild is a cache warm, never a gate: any failure prints `frontend prebuild failed` and the
window carries on, and `ensure` rebuilds a missing or mismatching `.next` itself because the key
names every build input (source digest, node version, baked values; it holds no path). A
lockfile, workspace or patch change skips the prebuild: the start installs, then builds. A host whose `.env` does not say `MEIVA_MACHINE_SERVE_GATEWAY` true skips it before checking anything out. Adopting the staged build replaces the serving `.next`, so a recovery switch back to OLD rebuilds the frontend at that start (30-45 s) instead of reusing OLD's build. The stage
(a worktree and a `node_modules` copy, about 1 GB) is left in place after the switch so the outage
does not spend seconds deleting it; the next prestage removes it first. Verified on a real build:
only `.next/required-server-files.{json,js}` embed the build directory, and `next start` does not
read those paths, so a `.next` built in the stage serves from `ui/web/`
([frontend build reuse](../../base/cluster/docs/frontend-build.md)).

## Step timings

The log carries no timestamps, so each step of the window ends with a `timing: <step> N.Ns` line
(preflight, kept-root check, stored-schedule verify, prestage, silence open, stop wave, switch
wave, gateway start, runner starts, verify). The stored-schedule verify dry-imports every stored
schedule script in its own interpreter; it runs half the host's CPUs of them at once (~85 s for 242
scripts one after another), and it is the step that dominated the window before the stop and
again after the start.

## One runner never strands the cluster

Every selected host must pass host preflight, fetch, dependency pre-stage and the target
compatibility checks before the outage silence opens or any service stops. Harness prestage
and staged readiness read the catalog from the same target commit. Reusing the serving
interpreter when dependencies are unchanged warms caches without preparing a second virtualenv.
The target source takes priority over the serving checkout and its editable install. A source
mismatch refuses the step before an external harness installer runs. A refusal names
the failed host and step. During stop and switch, a failing runner can be *deferred*: later
waves skip it and the healthy hosts finish the update. If the rollout changes the database
schema, a failed runner stop aborts before the gateway stop and the runners already stopped
are recovered. A deferred runner needs a catch-up window once reachable. The window exits 3
for a partial rollout with `DEFERRED:` lines and a machine-readable
`fleet-update-result: {"status": "partial", "deferred": [{host, step, reason}], "failed": [...]}`.
The `failed` list names hosts attempted after the switch whose start or verification failed.
With split halves, run `up` naming the runners that completed `down`.

The gateway ending the window is bounded by one fact: migrations run in the gateway's own start
(`up`), never in `down`. A gateway stop failure brings back the hosts already stopped
([failed-stop recovery](fleet-update-window/failed-stop-recovery.md)); a gateway switch failure
returns every host to the commit its probe read and starts the serving ones again, gateway first;
a gateway start failure (a migration included) is the one failure that leaves the cluster
stopped, because the old code is not started over a database the new start may have migrated: the
summary says so and `up` is rerun once the gateway is fixed.

## The up half

Ordered steps (`meiva start` on gateway then runners, roster convergence,
`meiva packages refresh`, drift checks and silence expiry) and completion
gates live in [Fleet update up half and completion gates](fleet-update-window/up-half.md).

A gateway failure ends the half and names the step to fix. Refusals exit 2, failed
operations exit 1 and partial windows exit 3. `--dry-run` reads the target and host facts
and prints the plan to the console. It skips checks that need a fetched target worktree
or a published receipt and reports them as skipped. It leaves Git, host state, receipts
and the operator's update log untouched. `run --dry-run` previews both halves.

## The operation identity

A window mints one identity and stamps it on every effect command it sends
(`plan/operation.py`); each host's own `meiva` reads it back into the caller block of its
lifecycle audit row (`base/native_process/root_control/client.py`, written by
`cli/database/lifecycle_audit.py`). Three facts come out of it, and a reader gets them from
`meiva cluster ops`:

- `MEIVA_OPERATION_ID` — one per window, minted at the entry, never derived from a time or a
  host, so a five-host restart is one operation rather than five unrelated stops.
- `MEIVA_OPERATION_INITIATOR` — `user:<name>@<host>` for an immediate window, or the
  explicit `user` / `agent:<id>` source for an OS-scheduled window; the name of the machine that started it survives in the row's
  `spawn.ssh_connection` even when this is empty.
- `MEIVA_OPERATION_GATE` / `MEIVA_OPERATION_GATE_REASON` — `satisfied` when the target was
  resolved through the certified channel (`stable` or `latest`); `overridden` when the operator
  asked for `--track-branch`, and the reason names the branch. This is the field that makes a
  bypass of the release gate a queryable fact instead of an assumption.

Only effect commands carry it: a read is a question, not an operation.

## Contracts

```meiva-contract
id = "complete-update"
kind = "invariant"
statement = "Run requires a target and every explicit lifecycle choice. Missing or conflicting inputs exit 2 before any host is touched. The stop and start choices pass through to each host, with the infra choice sent only to the gateway. Run executes down then up in one log after every selected host passes preparation. A gateway failure names the failed half for recovery. A failed gateway stop or switch recovers hosts on their old commit, while a gateway start failure leaves the cluster stopped. A runner failed at stop or switch can be deferred, yielding exit 3 and a fleet-update-result line. A schema-changing window with a failed runner stop recovers stopped runners before stopping the gateway. Dry-run previews both halves without durable changes."
code = ["cli/fleet_update/__init__.py:main", "cli/fleet_update/down.py:down", "cli/fleet_update/plan/release_target.py:resolve_update_target"]
tests = ["cli/tests/fleet_update/test_fleet_update_run.py::test_runners_stop_first_and_start_last", "cli/tests/fleet_update/test_fleet_update_run.py::test_run_does_not_enter_up_after_the_gateway_fails_down", "cli/tests/fleet_update/test_fleet_update_deferral.py::test_a_runner_that_goes_dark_at_switch_does_not_strand_the_cluster", "cli/tests/fleet_update/test_fleet_update_run.py::test_run_reports_up_failure_without_repeating_down", "cli/tests/fleet_update/test_fleet_update_run.py::test_run_dry_run_plans_both_halves_without_mutation", "cli/tests/fleet_update/test_fleet_update_run.py::test_run_uses_one_log_and_accepts_both_halves_options", "cli/tests/fleet_update/test_fleet_update_run.py::test_run_requires_a_target_before_contacting_hosts", "cli/tests/fleet_update/test_fleet_update_choices.py::test_the_operators_arguments_are_spliced_verbatim_into_each_hosts_stop_and_start", "cli/tests/fleet_update/test_fleet_update_choices.py::test_missing_choices_are_all_listed_at_once_and_no_host_is_touched", "cli/tests/fleet_update/test_fleet_update_gates.py::test_uncertified_or_tampered_targets_refuse_exit_2_before_any_ssh_command"]
```

The gateway stops after every runner and starts before any runner; NEW is fetched on every host before any stop; the switch follows the stops; the drift checks run last and every one runs, so a red never skips the refresh; a gateway failure ends the half (refusals exit 2, failures exit 1, a deferred or failed runner exit 3).

Parent: [CLI](cli.md).

## Scheduled host-owned update

`meiva update run --at +5m --source agent:123 ...` accepts the same explicit
stop/start choices as `run`, including `--message TEXT` or `--no-message`.
Use `--source user` for a human initiator. `--at` accepts positive relative
seconds/minutes/hours/days (`+60s`, `+5m`) or a future ISO timestamp with timezone.
It requires `--execute` and schedules the complete `run` window.

Submission is safe from an agent shell: it resolves and pins the target SHA,
performs the ordinary host preflight, fetch, root/schedule checks and prestage,
then warns every currently running agent except the initiator. Sleeping agents
receive no submission message. Preparation or timer registration failures exit
2 without stopping any service. The submitting agent must finish its turn before
the deadline, as it is included in the final running-agent check.

The local operator host owns a systemd user timer on Linux or a launchd one-shot
on macOS (the latter owns its deadline wait outside Meiva). The private record
under `<log-dir>/scheduled/<operation_id>.json` holds `run_at`, `initiator`, the
pinned target and outcome. The command prints its path. Inspect or cancel it with
`meiva update status RECORD` / `meiva update cancel RECORD`. Cancellation refuses
an executing job. Retain the operator checkout, interpreter and records until the
operation finishes; they must live outside the serving checkouts being switched.
Submission refuses the local serving `~/.meiva/source` checkout/interpreter; invoke
the command with the independent operator checkout's own `.venv/bin/meiva`.
The host user manager / macOS GUI login must remain available for execution.

At the deadline the job rechecks preparation and queries every directory page
immediately before stop. If any agent is running, it stops no service and sends
the busy list to the recorded agent initiator and those running agents. Otherwise
it performs the ordinary down/switch/up chain and sends the recorded agent
initiator the result after up and its verification. A non-busy preflight refusal
also receives a failure receipt. The worker suppresses its final receipt only
when the busy gate already delivered a notice to that initiator; exit 2 alone
does not establish delivery. A `user` initiator reads the
record and logs. Failed message delivery leaves the durable record and log for
recovery. This is one strict attempt: agent activity can change after the check,
and there is no inbox lock or automatic retry. Direct synchronous run/down keep
the existing agent-shell refusal.
