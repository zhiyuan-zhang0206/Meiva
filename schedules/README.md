# Schedules

This directory owns the installed schedule payloads and their policy. Every
built-in is a declarative `cron` or `every` run-to-completion program. Public
schedules also support one-shot `at` triggers. Schedules run in the host's
`HostScheduleEngine`; manage them through `meiva.schedules`, `meiva schedules`, or
Settings > Schedules in the web UI. The engine is documented in
[the host schedule engine decision](../docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md).

## Where an entry script lives

**An entry script sits beside the job it composes, and the manifest addresses it by a relative
path.** `schedules/` is the registry's facade, not a place for scripts: a new schedule adds
`"script": "jobs/<area>/thing-schedule.py"`. The manifest carries relative names,
and loading it refuses a script that is missing or outside `schedules/`. Keeping the entry next to its job also means a reader who opens the entry
sees the module it composes in the same directory.

## Built-in schedules

Meiva ships a set of built-in schedules, declared in
[`manifest.json`](manifest.json) next to their script templates in this
directory. Every host creates each built-in **disabled** in its own `host.db`, in its system
zone; a user starts it where it should run with `meiva schedules start`. No host runs a
built-in it was not told to run.

| Schedule | Trigger |
|----------|---------|
| `harness-cli-update` | cron `30 4 * * *` |
| `claude-auth-keepalive` | cron `10 0,6,12,18 * * *` |
| `memory-sync` | every `3600` seconds |
| `self-evolution` | cron `0 2,8,14,20 * * *` |

- `harness-cli-update` and `claude-auth-keepalive` are per-machine work: enable them on every
  host whose harness CLIs they should keep current. `harness-cli-update` runs native `<cli> update` for installed `claude`, `codex`,
  and `agy` with upgrade-only checks and rollback on verification failure
  (installing any of the three that is missing), writing update logs to
  `$MEIVA_HOME/onboarding/install-log.jsonl` and emitting `harness_cli_update_round` telemetry
  without waking agents. It does not wait for running sessions: a Codex turn that runs during the
  update loses its command tools until it ends
  ([updates under a running session](../base/lm/harness/docs/cli-convergence.md#updates-under-a-running-session)).
- `claude-auth-keepalive` runs every six hours (`10 0,6,12,18 * * *`, off the workday peaks). Each
  machine runs one minimal `claude -p` (model `haiku`, no tools, no session persistence, fixed
  prompt on stdin, 120 s timeout) so the CLI refreshes its own login and writes the rotated
  credentials back; a machine that goes days without a Claude Code run would otherwise let the
  access token expire and eventually lose the login.
  The schedule never calls the OAuth refresh endpoint and never reads or writes a credentials file:
  the refresh token is single-use and a second refresher would race a running CLI for it. It checks
  `claude auth status --json` first and makes no model call when `loggedIn` is false or its `loginExpiresAt` has passed (`login_expired`).
  That expiry is the hard end of the interactive login, which no refresh moves: a round whose login ends within seven days prints a
  `WARNING` line and emits `expires_soon=true` with `login_expires_at`, so the user hears it before the sessions stop (seven days at the
  six-hour cadence is 28 warning rounds, enough to reach a user away for most of a week; a fresh login lasts 30-45 days, so it never warns). Both child processes run in the user home's directory with
  `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, the retired subscription-token variable and `CLAUDE_CONFIG_DIR` absent from their environment, so the CLI
  uses the subscription login (and bills no API key) and loads no project settings from the schedule's working directory. A round never
  raises: a missing executable (`claude_not_found`), a logged-out machine (`not_logged_in`), a
  non-zero exit (`nonzero_exit`) or a timeout (`timeout`) is printed to the schedule log with the
  exit code and the last lines of stderr (credential-shaped text masked) and emitted as
  `claude_auth_keepalive_round` with `status="failed"`; the round does not retry, because every
  retry would be another model call for a condition that does not change in minutes.
- `memory-sync` keeps the Vault checkout (`$MEIVA_HOME/vault`) in step with its `origin`;
  enable it on every host that shares that repository. An interval trigger counts from when a host
  enabled it, so hosts run at different minutes. A remote-backed checkout stays on its machine's
  `sync/<machine>` branch, which is `origin/main` plus the notes not merged yet. A round:
  1. switches a checkout on `main` to `sync/<machine>`, carrying uncommitted files; a checkout on
     another branch or a detached HEAD fails the round untouched;
  2. commits the notes under `memory/`, `sources/` and `papers/` with `git commit`, so the pool's
     hooks run, with this interpreter's directory first on `PATH` for their `python3`;
  3. merges this machine's open pull request with a merge commit when none of its checks is
     pending or failed;
  4. merges `origin/main` into the branch;
  5. pushes what `main` still lacks to `sync/<machine>` without force and opens the pull request
     if none is open. It does not wait for checks; the next round reads them.

  A note therefore reaches the other hosts after about two rounds. GitHub traffic authenticates
  with `gh auth git-credential` over HTTPS, including for an SSH `origin`; the host's login
  session supplies the `gh` login. A vault that is not a Git checkout or has no `origin` is a
  successful no-op. A round fails, with the reason in the run record, when a command fails, a
  check on the pull request failed, a hook refuses the commit, or a note conflicts with
  `origin/main`. After a refused commit nothing stays staged, the files stay as written and the
  round still takes `main` in where git can do so without overwriting them. A conflict names the
  files and keeps the local version, and the checkout stays behind `main` until someone resolves
  it, in the checkout or on the pull request. Merge `sync/*` pull requests with a merge commit:
  after a squash, a note edited again can conflict with itself.
- `self-evolution` is a **metered schedule** carrying a **metered wake** policy (see
  [Cluster and liveness vocabulary](../docs/conventions/architecture/vocabulary.md#the-words)):
  a `cron` cadence polls deterministic signals every six hours at zero LLM cost, while the
  metered wake policy decides whether enough real activity has accumulated to wake `owner_agent`
  (enable on one coordinator host only). Every six hours it reads `$MEIVA_HOME/self_evolution/config.json`
  (`owner_agent` plus optional `thresholds` where `null` disables a dimension); when that file is
  absent it prints a setup hint and exits 0 so fresh deployments stay safe. It polls
  `POST /api/fleet/activity` with per-host incremental cursors from `state.json`, automatically
  excludes `owner_agent` when configured as a UUID so its own turns never trigger the next round,
  drops empty and synthetic probe messages while retaining real `user` and `question_answer`
  rows, and stays silent while no enabled threshold is crossed (default OR thresholds: 300 real
  user messages, 2,000 turns, 150 spawned agents, $800 estimated cost, 50 active work hours, or
  168 elapsed hours when there is real activity; `min_output_tokens` is optional). On cold start,
  the first waiting round records `window_started_at` without advancing `host_cursors` so an idle
  cluster never triggers on wall-clock alone. When any threshold is met (or with `--force` and
  real activity), it writes `user-messages.jsonl`, `activity-summary.json`, and `manifest.json`
  (all `0600`) under `$MEIVA_HOME/self_evolution/batches/<batch_id>/`, wakes `owner_agent` with
  `triggered_by` reasons and deterministic idempotency key `self-evolution-batch-<batch_id>`, and
  updates `state.json` — advancing cursors strictly for reachable hosts absent from
  `unavailable_hosts`, so offline hosts never lose activity. Manual runs also support `--dry-run`
  and `--init-cursor` (to baseline cursors and `window_started_at` without ingesting history).
- `harness-cli-update` and `claude-auth-keepalive` work on the user home
  resolved by `base.paths.home.user_home()`, not the host home: the
  harness CLIs and their logins live in the account's home, and the schedule script sets its child
  `HOME` to that same authority. Neither checks for a production identity; a built-in is created
  disabled, so only
  a host a user enabled it on runs it.

Built-in slots sit in off-peak hours: daily and weekly fires land outside the
working day in cluster time.

### How built-ins get created

`meiva_meta_harness/agent_host/daemon/schedules/builtin_schedules.py` loads the manifest strictly: an unknown field, a
repeated name, an invalid trigger or a missing script fails it. At start, before the engine, each
host reconciles it into `host.db` (`host_schedules/builtins.py`). A built-in is a node script
schedule whose `script_ref` is `builtin:<name>`, and each run reads its script from the release
the host loaded.

- A missing built-in is created disabled in the host's system zone. A host whose zone has no IANA
  name creates none and logs why.
- An existing one gets the release's description, trigger and timeout. It keeps its enabled state
  and the zone it was created in, and an enabled one is rescheduled when its trigger changed.
- A built-in the release no longer ships is deleted if the release created it, it is disabled
  and it never ran. One a user enabled, or one that ran, is kept with the reason in
  `last_error` and a log warning; the user stops and deletes it.

A built-in whose script the running release does not ship is refused at its slot, with the reason
in `last_error`. The earlier resync-from-repo rule is recorded in
[its decision](../docs/decisions/agents/scheduling/2026-10-03-builtin-schedules-resync-from-repo.md).

### Adding or changing a built-in

Edit the script template and the manifest entry (name, description, script, trigger and
timeout), PR it, and deploy.

Four places change together; each one left out fails a directory-wide gate
rather than a review:

1. **The template.** `tests/components/base/test_schedule_timezone.py` sweeps
   every `*-schedule.py`. Timezone-sensitive work reads `cluster_timezone()`;
   the cron expression and canonical timezone policy live in the manifest.
   Jobs that branch by slot read `MEIVA_SCHEDULED_FOR`, not the host clock.
2. **`meizel.toml`'s `[uses]`.** An import of a sibling directory (a template
   imports `schedules/jobs` for the entry, and
   `schedules/plans` for the decisions) needs its declared edge, or
   `meizel check` fails the locality gate.
3. **The manifest entry and this table.**
4. **`meiva_meta_harness/agent_host/daemon/schedules/tests/test_builtin_schedules.py`**, whose
   repo-manifest test names every entry.

A template is thin: its `__main__` block reads the scheduled slot, timezone, and
user inputs once, builds the values its job needs, performs one round, and exits.
What a schedule decides lives in a strict pure module
under `schedules/plans/`, and what it does lives in a shell under `schedules/jobs/`.
Materialization changes the script directory, not the installed module
roots (`schedules/tests/test_scripts_entry.py` runs every template from a copy). Tests
live in `schedules/tests/`.

A node schedule runs a `.py` template via `python -B -m meiva_meta_harness.agent_host.invocation.host_schedules.script_runner run.py` (with `-I` for node schedules) in
`state/node-schedules/<id>/` with a clean `sys.argv` — just its own path, exactly what
`python <script>` would give it — so a template's CLI takes its own flags only (keep them usable
for manual runs). Scripts whose last top-level `def run` can be called with zero arguments (no
required positional/positional-only or keyword-only parameters, e.g. `def run() -> ScheduleRunResult:`
or `def run(opt=1) -> ScheduleRunResult:`) must return a `ScheduleRunResult` (`.noop`, `.wake`,
`.stop`, `.cancel`), serialized to `MEIVA_SCHEDULE_RESULT_PATH`. Scripts without a zero-arg
top-level `def run` (including all release built-ins and legacy imperative scripts with helper
functions such as `def run(a, b)` or `def run(*, cmd)`) run as `__main__`, where exit status 0 means
`noop` and `stdout`/`stderr` go only to `latest.log`. The engine enforces a per-host concurrent script cap
(default 6, deferring excess due scripts to the next tick) and disables an agent script schedule
after 5 consecutive failures with one `:circuit_open` notice (node schedules are not auto-disabled).
The engine sets `MEIVA_SCHEDULE_ID` and the slot it fires for
(`MEIVA_SCHEDULED_FOR`). The entry binds the process identity from that launch environment
(`actor="schedule:<id>"`, `owns_loop=False`); a schedule process holds only the schedule socket
for reserve/send, so agent and schedule reads fail by name instead of dialing another socket.
The process table builds a closed environment with the OS account's `HOME`, separate
`MEIVA_NODE_HOME` and `MEIVA_HOME` paths, the row's `TZ`, and the loaded release on `PYTHONPATH`.
SDK consumers load host credentials from the credentials file as needed.
The bundled harness jobs use the table's closed schedule-job recipe for their CLI subprocesses.
Each command has its own tree timeout and stays in the schedule's process group.

## Deployment notes

- **`host.db` is authoritative.** Each run writes the script of its row (an imported or
  user-created script, or the release's built-in) to `state/node-schedules/<id>/` and runs it
  there; editing that copy changes nothing.
- **Cron expressions are read in the row's zone.** A built-in takes the host's system zone when it
  is created, and the engine exports the slot it fires for as `MEIVA_SCHEDULED_FOR`.
- **Each slot has one run and one process.** A slot due while the previous run is still running
  is skipped. The process reads no stdin, writes `latest.log`, and owns a process group.
  The host kills that group immediately at timeout or shutdown. On restart, before firing new
  slots, it kills a group a killed host left if `run-claim.json` proves the process is still that
  run (same machine, pid and birth). A failure records `last_error` (the exit status and the
  end of the log) and one failed run; a recurring schedule fires once for the latest missed slot
  and never replays the others.
- **A template change reaches a host at its next start**: the reconcile resyncs the row and the
  next run reads the new script. `meiva schedules ls` shows what a host runs.
