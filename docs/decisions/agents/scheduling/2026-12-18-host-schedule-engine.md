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

Production held 25 live rows on four hosts: 20 message schedules and 5 scripts, all in the
`Asia/Shanghai` system zone. No built-in from `schedules/manifest.json` was provisioned on any
host.

Several defects followed from this split:

- An `execution_unknown` occurrence blocked every later fire, until #10000 settled such runs.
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
    without replay, overrun skip, retry backoff, and run settlement. The cron arithmetic sits
    beside it in `triggers.py`.
- **One row shape in two places.**
  - An `AgentSchedule` lives in its owner's `agent.db` and only delivers a message. It travels
    with the agent and is fenced by the agent's custody gate.
  - A `NodeSchedule` lives in `host.db` and delivers a message or runs a script, either a
    release built-in or an operator-approved imported script.
  - A message fire is one commit in the owner's `agent.db`: the outbox row, under the key
    `schedule:<owner>:<id>:<slot>`, and the cursor advance together.
  - An error is recorded and never stops a schedule.
- **Approvals.** The approval plane is deleted. Message schedules need no approval. Built-ins
  are release code. Imported scripts keep their digest, which only an operator CLI changes.
- **Script runs never outlive the host.** A host stop or start kills a running script and records
  it `interrupted`. A run whose process group is gone always settles. There is no
  re-adoption.
- **Schedule processes.** They reach `HostCapabilityService` over the one host SDK socket as
  `machine-schedule:<node>`.
  - They may message any agent.
  - They may read status and interrupt only the agents they spawned, through a node-anchored
    call path that also replaces the `/mcp` roster anchor.
- **Timezone.** Every row stores an IANA zone. An omitted zone is the host's system zone at
  creation time, and creation fails fast if that zone has no IANA name. Built-ins use each host's
  system zone. Script children get `TZ`.
- **Built-ins.** They are reconciled from the running release's manifest. On an existing host
  they are created disabled, and an operator enables each with `meiva schedules start`.
- **Migration.** It is expand-contract:
  1. A release that fences the old runners on an import marker.
  2. A one-off `host schedules import` in the cutover, copying the old rows 1:1. Scripts move
     their working directory to `<home>/state/node-schedules/<id>/`. The Codex usage collector
     (`schedule_id=52` on one host, `meiva_usage:codex-wuji`) is retired.
  3. `host schedules unimport` in the cutover rollback.
  4. A finalize step that removes `machine_schedules` from `host.json`.
  5. A later release that drops the legacy tables.

  `external_schedules` is dropped together with the other `external_*` tables.
- **Adversarial batch.** The weekly adversarial batch and its strict xfail are retired. The engine
  ships without eval-isolated spawned workers.

## Alternatives rejected

- **Re-adopting script runs after a restart.**
  - The host SDK authenticates a process only as its descendant, and its registrations are held
    in memory, so re-adoption needs a new ownership token and a stable socket path.
  - Killing the run and resuming at the next slot is simpler and observable.
- **Re-homing imported machine message rows into their creators' `agent.db`.** This changes the
  origin principal a receiver sees, and it needs a live creator. The import is 1:1 instead.
- **Keeping per-script message target lists.** Scripts are release code or operator-approved,
  and `send` is not a lifecycle action. Attribution to `machine-schedule:<node>` is kept.
- **A fleet-wide time base for built-ins pinned in the manifest.** That puts a fleet fact in the
  repository.
- **Enabling every built-in on every host at the switch.** No built-in had run anywhere. Eight
  loops starting at once on four hosts is a change an operator should choose.
- **Per-agent polling tasks, or a host.db copy of agent schedule cursors.**
  - Polling about 1k databases each second is wasteful.
  - A second copy of the cursor is a second truth.
  - Instead the engine keeps an in-memory due heap built from the active agents' databases at
    start and updated by its own writes and by agent activation.

## Consequences

- `meiva.schedules.*` and the `/mcp` schedule tools lose `machine` and `script`. `list()` and
  `get()` read the caller's own schedules.
- The CLI and web keep their keys and scopes, so a mixed-version fleet still lists. The
  `external` scope disappears only after every host runs the engine.
- Rolling back across the switch resumes the old runners from the engine's cursors. At most the
  slot in flight differs.
- If usage-balance collection is still needed, it is a separate design. It is not a schedule
  this engine keeps.
