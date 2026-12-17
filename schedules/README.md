# Schedules

This directory owns the installed schedule payloads and their policy. Every
built-in is a declarative `cron` or `every` run-to-completion program. Public
schedules also support one-shot `at` triggers. Schedules run in the host's
`HostScheduleEngine`; manage them through `meiva.schedules`, `meiva schedules`, or
the `/control/schedules` page. The engine is documented in
[the host schedule engine decision](../docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md)
and [the host runtime guide](../services/agent_runner/agent_host/lifecycle/docs/host-local.md#schedules).

## Where an entry script lives

**An entry script sits beside the job it composes, and the manifest addresses it by a relative
path.** `schedules/` is the registry's facade, not a place for scripts: its direct-entry count is
capped at 20 like every other directory, and thirteen entry scripts already fill it. A new schedule
therefore adds `"script": "jobs/watch/thing-schedule.py"` and `"command": "python
jobs/watch/thing-schedule.py"` — the manifest already carries relative names, and
`test_every_builtin_command_runs_the_script_the_manifest_names` proves the command still runs the
file the manifest names. Keeping the entry next to its job also means a reader who opens the entry
sees the module it composes in the same directory.

## Built-in schedules

Meiva ships a set of built-in schedules, declared in
[`manifest.json`](manifest.json) next to their script templates in this
directory. The manifest is the single expression of the built-in policy
(user ruling 2026-08-11, pre-open-source):

| Schedule | Trigger | Class | Default |
|----------|---------|-------|---------|
| `c9-daily-report` | cron `0 5 * * *` | product | **enabled** |
| `debt-sweep-daily` | cron `30 6 * * *` | product | **enabled** |
| `memory-arbiter` | cron `0 4,7 * * *` | product | **enabled** |
| `model-update-tracker` | cron `0 6 * * *` | product | **enabled** |
| `harness-cli-update` | cron `30 4 * * *` per machine | product | **enabled** |
| `claude-auth-keepalive` | cron `10 0,6,12,18 * * *` per machine | product | **enabled** |
| `attention-report` | cron `0 * * * *` | product | **enabled** |
| `log-cred-mask-monthly` | cron `0 10 15 * *` | operator | disabled |
| `qa-keepalive` | every 600 s | operator | disabled |

`attention-report` sends the user's attention over the past hour (switches between agents,
glances, looks without a message, time in quiet hours), the switch counts of the last 5 hours and 7 days and their
previous seven days, to the agents listed in `MEIVA_ATTENTION_REPORT_AGENTS`. It ships enabled
and requires both an explicit `MEIVA_TIMEZONE` and at least one recipient; see [`base/agents/inbox/attention`](../base/agents/inbox/attention/README.md).

- **product** schedules (self-evolution, memory, model
  tracking, debt clearing, CI observability, harness CLI convergence) are Meiva's own
  improvement loops — they ship and start by default.
- `harness-cli-update` runs at 04:30 cluster time with `placement: "per_machine"`. It provisions
  a schedule row (`harness-cli-update:<machine>`) on every registered runner host (`role @> '{agent-runner}'`).
  Each machine independently converges its locally installed external harness CLIs (Claude Code, OpenAI Codex,
  Antigravity, Droid) to the catalog versions pinned in this checkout, writing non-disruptive update logs to
  `$MEIVA_HOME/run/harness-cli-update.log` and emitting `harness_cli_update_round` telemetry without waking agents.
- `claude-auth-keepalive` runs every six hours (`10 0,6,12,18 * * *` cluster time, off the workday peaks) with `placement: "per_machine"` (rows
  `claude-auth-keepalive:<machine>` on every `agent-runner` host, like `harness-cli-update`). Each
  machine runs one minimal `claude -p` (model `haiku`, no tools, no session persistence, fixed
  prompt on stdin, 120 s timeout) so the CLI refreshes its own login and writes the rotated
  credentials back; a machine that goes days without a Claude Code run would otherwise let the
  access token expire (the `meiva_usage` Claude card then waits on it) and eventually lose the login.
  The schedule never calls the OAuth refresh endpoint and never reads or writes a credentials file:
  the refresh token is single-use and a second refresher would race a running CLI for it. It checks
  `claude auth status --json` first and makes no model call when `loggedIn` is false or its `loginExpiresAt` has passed (`login_expired`).
  That expiry is the hard end of the interactive login, which no refresh moves: a round whose login ends within seven days prints a
  `WARNING` line and emits `expires_soon=true` with `login_expires_at`, so the user hears it before the sessions stop (seven days at the
  six-hour cadence is 28 warning rounds, enough to reach a user away for most of a week; a fresh login lasts 30-45 days, so it never warns). A machine whose
  environment carries `CLAUDE_CODE_OAUTH_TOKEN` (the cluster-pinned `claude setup-token` token every session then signs in with) skips the
  round (`oauth_token_configured`): that token does not rotate, and the interactive login is no longer the one in use. Both child processes run in the user home's directory with
  `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN` removed from their environment, so the CLI
  uses the subscription login (and bills no API key) and loads no project settings from the schedule's working directory. A round never
  raises: a missing executable (`claude_not_found`), a logged-out machine (`not_logged_in`), a
  non-zero exit (`nonzero_exit`) or a timeout (`timeout`) is printed to the schedule log with the
  exit code and the last lines of stderr (credential-shaped text masked) and emitted as
  `claude_auth_keepalive_round` with `status="failed"`; the round does not retry, because every
  retry would be another model call for a condition that does not change in minutes. A non-production
  identity skips, as `harness-cli-update` does.
- **operator** schedules (cluster-operator tooling) ship with the product but
  start **disabled**: they exist so they are discoverable, and start only when
  the operator enables them.

The `runtime-invariant-watch` and `agent-watch` schedules were retired: every signal they judged
lived in PostgreSQL tables (Runtime Protocol turn, effect and stream rows; `agents_meta`, shell
TTLs and the schedule fire log) that the host runtime does not keep, so on a host-runtime node
they had nothing to read.

Built-in slots sit in the off-peak trough: the cluster workday peaks at
09:00-12:00 and 14:00-18:00 cluster time, so every daily and weekly fire lands
outside it.

[The debt sweep](docs/debt-sweep.md) keeps its decisions in strict modules under
`schedules/plans/` and its effects in shells under `schedules/jobs/`.

### How built-ins get created

`base/daemon/schedules/builtin_schedules.py` loads and validates the manifest. The host schedule
engine runs rows; it does not yet create the built-in rows from the manifest, so a built-in
exists on a host only as a node schedule an operator created or an earlier release imported.
Until the release reconciler lands, the manifest and the templates are the source of truth for
what a built-in should be, and `meiva schedules` shows what a host actually runs. Rationale of
the earlier resync-from-repo rule:
[decision](../docs/decisions/agents/scheduling/2026-10-03-builtin-schedules-resync-from-repo.md).

### Adding or changing a built-in

Edit the script template and the manifest entry (name, class, default_enabled,
description, trigger and timeout), PR it, and deploy.

Four places change together; each one left out fails a directory-wide gate
rather than a review:

1. **The template.** `tests/components/base/test_schedule_timezone.py` sweeps
   every `*-schedule.py`. Timezone-sensitive work reads `cluster_timezone()`;
   the cron expression and canonical timezone policy live in the manifest.
   Jobs that branch by slot read `MEIVA_SCHEDULED_FOR`, not the host clock.
2. **`meizel.toml`'s `[uses]`.** An import of a sibling directory (a template
   imports `schedules/jobs` for the entry and agent calls, and
   `schedules/plans` for the decisions) needs its declared edge, or
   `meizel check` fails the locality gate.
3. **The manifest entry and this table** — name, class, `default_enabled`,
   description.
4. **`base/daemon/schedules/tests/test_builtin_schedules.py`**, whose
   repo-manifest test names every entry's class and the set of schedules that
   start by default. A new entry cannot pass by carrying the right class and the
   wrong default.

A template is thin: its `__main__` block reads the scheduled slot, timezone, and
operator inputs once, builds the values its job needs, performs one round, and exits.
What a schedule decides lives in a strict pure module
under `schedules/plans/`, and what it does lives in a shell under `schedules/jobs/`;
[declarative rounds and the agent directory](docs/loop-and-directory.md) say how. The
C9 job imports its accounting dependency through `scripts.ci.pull_requests.accounting`
where it runs. Materialization changes the script directory, not the installed module
roots (`schedules/tests/test_scripts_entry.py` runs every template from a copy). Tests
live in `schedules/tests/`.

A node schedule runs a `.py` template as `python schedule.py` in
`state/node-schedules/<id>/` with a clean `sys.argv` — just its own path, exactly what
`python <script>` would give it — so a template's CLI takes its own flags only (keep them usable
for manual runs). The engine sets `MEIVA_SCHEDULE_ID` and the slot it fires for
(`MEIVA_SCHEDULED_FOR`).

## Machine placement & Multi-machine operation

Every schedule row records a target `machine`, an optional `owner_plugin`, and an
optional owner agent. Declarative owner placement defaults to the agent's machine;
system rows default to the gateway when no machine is explicit.

- **Per-machine schedule manager**: `schedule-manager` runs on all cluster nodes (`capabilities=Capabilities.BOTH`, `requires_db=True`, `db_access="runner"`). Each instance reconciles only rows where `machine = self._machine_name`.
- **Split-unit tie-breaker**: On hosts with multiple units sharing a machine name (such as preview environments), `is_active_unit()` inspects `machine_units` and activates the instance on the serving gateway unit (or the lowest lexical home path). Inactive units yield reconcile and request loops.
- **Machine migration**: An idle schedule keeps its durable next-fire state and launches on the newly assigned manager; machine moves and deletion wait until an active run finishes.
- **Placement status API**: The gateway evaluates placement health via `judge_placement()`:
  - `healthy`: machine is registered and reachable.
  - `unplaced`: schedule row has no machine assigned (`NULL`).
  - `unregistered`: assigned machine does not exist in the `machines` table.
  - `unreachable`: assigned machine has no active heartbeats or units.
  - `stalled`: machine is unreachable and the schedule is currently active or enabled.
- **Cross-machine log capture RPC**: Remote reads dispatch `schedule_capture` to `agent_ops`; schedules read host-local `latest.log`.

## Deployment notes

- **The DB is authoritative.** The manager materializes each schedule's script
  from the `schedules` table to its system or host-local schedule directory; editing
  only the on-disk copy is overwritten at the next launch/restart. Change a
  schedule through its definition or the SDK, never by editing the
  materialized file.
- **Cron expressions are cluster wall clock.** Provisioning resolves an omitted
  manifest timezone to `MEIVA_TIMEZONE`, so `0 4 * * *` means 04:00 cluster
  time on every host. The manager persists the resolved timezone and exports
  the selected UTC slot as `MEIVA_SCHEDULED_FOR`; the host OS timezone never
  enters the decision.
- **Report recipients are operator knobs.** A daily report resolves its
  recipient from its own `MEIVA_*_REPORT_AGENT` variable when set — a numeric
  agent id, and a malformed value stops the schedule at its start instead of falling
  back — and otherwise from the fixed report label the script declares
  (`_REPORT_LABEL`). The variable is read once, when the script starts.
  `MEIVA_SELF_EVOLUTION_DAILY_REPORT_AGENT` defaults to agent 228, and an
  explicit empty value skips that report. The debt-clearing worker label comes
  from `MEIVA_DEBT_SWEEP_AGENT_LABEL`.
- **Each built-in slot has one run row and one process.** Admission commits a
  `schedule_runs` row before launch and refuses another open run for the same
  schedule. The process has no PTY, reads no stdin, writes `latest.log`, and is
  killed as a process group at its declared timeout. A failure records
  `last_error` and one failed run; recurring triggers advance once and do not
  retry the same historical slot in a storm.
- **Recovery catches up once, then resumes cadence.** An overdue recurring
  schedule fires its current `next_launch_at` once after manager recovery.
  `cron` and `every` then advance from `max(slot, now)`, skipping older history.
  Stateful watches keep their window in workspace `state.json`, so a process
  boundary does not reset alert streaks.
- **A template change reaches a running cluster at the next gateway startup**
  (see "How built-ins get created"). A resynced declarative schedule uses the new
  script on its next fire. A
  disabled row keeps its operator-selected state. `meiva schedules get <key>`
  shows the row's state. A one-off change to a single schedule that is not in the
  manifest goes through its definition or the SDK.
- Deploy a one-off system schedule with the SDK: `meiva.schedules.at(...)` with
  `owner_agent_id=None` (see the meiva-guide schedules skill).

The materialized copy lives under the schedule's system or agent workspace. The
database remains authoritative; never edit only the running copy.
