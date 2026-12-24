# One `HostScheduleEngine`: agent schedules in `agent.db`, node schedules in `host.db`

## Context

Station 4 of [the five-station architecture](../../2026-12-17-five-station-post-pg-architecture.md)
unifies schedules in `HostScheduleEngine`. On 2026-12-18 a host held schedule state in five
places, fired by three loops inside the host process:

- Declarative definitions imported from the retired PostgreSQL store, in each `agent.db` and in
  `host.db` (`host_schedule_definitions`, `schedule_occurrences`, `schedule_wake_intents`,
  `host_schedule_read_*`). The importer is gone, so nothing creates these rows any more.
- SDK and `/mcp` message schedules in `host.db` `external_schedules`.
- An unwritten projection (`cluster_schedules`, `cluster_schedule_runs`).
- An approval plane in `host.json` `machine_schedules` and in three registry fields.

Production held only a small number of live rows, mostly message schedules, all in the system zone.
No built-in from `schedules/manifest.json` was provisioned on any host.

Several defects followed from this split:

- An `execution_unknown` occurrence blocked every later fire, until a later fix settled such runs.
- One delivery error stopped an `external_schedules` row for good.
- `machine=` was stored but never honoured.
- Ids from two stores shared one namespace.
- Timezone defaults contradicted each other.

[The host configuration topology](../../runtime/hosts/2026-12-18-host-config-topology.md) adds two
constraints: the system timezone is the authority and a schedule carries its own zone, and
`host.json` only shrinks.

## Decision

- **One engine.** `HostScheduleEngine` runs inside `host_runtime` as one task and is the only
  writer of schedule rows. It replaces the machine runner, the per-agent runners, the
  `external_schedules` loop and the three read backends.
  - Its decisions live in the `strict` module
    `services/agent_runner/agent_host/invocation/host_schedules/plan.py`: trigger shape, catch-up
    without replay, overrun skip, and run settlement. The cron arithmetic sits
    beside it in `triggers.py`.
- **One row shape in two places.**
  - An `AgentSchedule` lives in its owner's `agent.db` and only delivers a message. It travels
    with the agent and is fenced by the agent's custody gate.
  - A `NodeSchedule` lives in `host.db` and delivers a message or runs a script, either a
    release built-in or the script text stored on the row (an imported or operator-created script).
  - A message fire is an outbox row under the key `schedule:<owner>:<id>:<slot>`: an
    `AgentSchedule` queues in its owner's outbox, a `NodeSchedule` (and a schedule script's
    `send_message`) in the node outbox in `host.db`, as `machine-schedule:<node>`. Either outbox
    delivers to the target's host, local or remote, once per key. A node schedule must accept
    remote targets: refusing them breaks schedules that message agents on another host.
  - A refused or failed fire skips that slot and becomes the schedule's `last_error`; it is not
    retried and it never stops a schedule.
  - A schedule is enabled (with a next fire) or stopped. Deleting or cancelling removes the row,
    and an `at` schedule that fired is stopped.
- **Approvals.** The approval plane is deleted entirely: `host.json`
  `machine_schedules`, the registry fields, script digests and `meiva schedules approve`. It
  protected nothing: on every host the host and every agent run as the same OS user, `host.db`
  is that user's `0600` file, and nothing sandboxes agent code, so an agent's `execute_code`
  can already read and write `host.db` (script text and digest alike), read the files a script
  reads and start persistent processes as that user. The import drops the approval data.
- **Script runs never outlive the host.** The host is each runner's parent and records only its
  process group id. A host stop or start kills a still-live group and records the run
  `interrupted`. Under the same host a run ends on its exit status: 0 succeeds, anything else
  or a kill at the deadline fails. There is no re-adoption and no outcome file.
- **A run that does not end holds its schedule.** Its process can survive the kill, for example while
  it hangs in the kernel. Its claim and its `running` record then stay, its schedule starts no other
  run, the kill is repeated every second, and `schedules` is degraded and names the process. A
  restarted host finds the claim and goes on in the same way. An Agent with such a run is not moved,
  because the other host would start a second run beside it.
- **Only a checked claim says that a process of an earlier host is gone.** One function answers it
  (`running_process`): there, gone, or not to be told. Recovery, the repeated kill and a move ask
  nothing else, and it is asked again before each signal, since the pid may be another program's by
  then. What cannot be told counts as there: a claim that cannot be read, is damaged or cannot be
  compared stays, holds its schedule and is looked at again. The same holds for a run history that
  cannot be read; its scope starts no script, and a one-shot stays due. Only a file that does not
  exist says that there was nothing. A move looks through the Agent's own directory, whether or not
  the Agent was active when the host started.
- **Schedule processes.** They reach `HostCapabilityService` over the one host SDK socket as
  `machine-schedule:<node>`.
  - They may message any agent.
  - They may read status and interrupt only the agents they spawned, through a node-anchored
    call path that also replaces the `/mcp` roster anchor.
- **Timezone.** Every row stores an IANA zone. An omitted zone is the host's system zone at
  creation time, and creation fails fast if that zone has no IANA name. Built-ins use each host's
  system zone. Script children get `TZ`.
- **Built-ins.** They are reconciled from the running release's manifest at host start. Every
  host creates each one disabled, and an operator enables each with `meiva schedules start` on
  the host where it should run. The manifest keeps no class, default or placement.
- **Migration.** One release switches. On its first start the host, as the only writer, imports
  the old rows once:
  1. It copies `host.db` and each `agent.db` it imports into a file beside the database.
  2. In one transaction per database it copies the old rows 1:1 into `schedules` and drops the
     legacy schedule tables. Scripts move their working directory to
     `<home>/state/node-schedules/<id>/`. The Codex usage collector (a
     `meiva_usage:<account>` job) is not imported.
  3. An `agent.db` that cannot be imported is left as it was. Its agent and the reason are
     recorded in `host.db` (`schedule_import_failures`), and `meiva schedules ls` shows them.
     Every later start tries only those databases again, so the fix is to repair the database
     and restart the host.

  The same release removes `machine_schedules` from `host.json` and the registry approval
  fields. There is no import marker, no fence for older runners and no `unimport`. Rolling back
  is a documented manual step: stop the host and restore the copies taken before the import.

- **Adversarial batch.** The weekly adversarial batch and its strict xfail are retired. The engine
  ships without eval-isolated spawned workers.

## Alternatives rejected

- **Expand-contract with a fenced import, an `unimport` rollback and a finalize step.** It adds a
  marker table, a second writer (a cutover CLI writing live databases) and a rollback path for
  a one-off event. Importing on first start with a backup beside each database is atomic per
  database, and restoring a file copy is a fix an operator can do by hand.
- **Retrying a refused fire with backoff.** A refusal (frozen agent, inactive target) is rare
  and visible as `last_error`; the next slot fires as usual.
- **Re-adopting script runs after a restart.**
  - The host SDK authenticates a process only as its descendant, and its registrations are held
    in memory, so re-adoption needs a new ownership token and a stable socket path.
  - Killing the run and resuming at the next slot is simpler and observable.
- **Re-homing imported machine message rows into their creators' `agent.db`.** This changes the
  origin principal a receiver sees, and it needs a live creator. The import is 1:1 instead.
- **Keeping per-script message target lists.** Scripts are release code or operator-created,
  and `send` is not a lifecycle action. Attribution to `machine-schedule:<node>` is kept.
- **A fleet-wide time base for built-ins pinned in the manifest.** That puts a fleet fact in the
  repository.
- **Enabling every built-in on every host at the switch.** No built-in had run anywhere. All
  the loops starting at once on every host is a change an operator should choose.
- **Per-agent polling tasks, or a host.db copy of agent schedule cursors.**
  - Polling every agent database each second is wasteful.
  - A second copy of the cursor is a second truth.
  - Instead the engine keeps an in-memory due heap built from the active agents' databases at
    start and updated by its own writes and by agent activation.

## Consequences

- `meiva.schedules.*` and the `/mcp` schedule tools lose `machine` and `script`. `list()` and
  `get()` read the caller's own schedules.
- The CLI and web keep their keys and scopes, so a mixed-version fleet still lists. The
  `external` scope disappears only after every host runs the engine.
- Rolling back across the switch means restoring the pre-import database copies. Fires the
  engine made after the import are not in the restored databases.
- If usage-balance collection is still needed, it is a separate design. It is not a schedule
  this engine keeps.

Superseded in part on 2026-12-24: [an agent's schedule can run a script again](2026-12-24-agent-script-schedules.md),
and [a one-shot is over only once it fired](2026-12-24-one-shot-fires-until-delivered.md).
