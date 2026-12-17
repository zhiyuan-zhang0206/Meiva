# Target process topology: host backend, stateless harnesses, one Execution Host, no placement generations

## Context

After the Postgres retirement, one machine runs one `host_runtime` process (#9898 retired the
supervision layer). That process does many jobs at once:

- it serves the operator HTTP API, `/mcp`, the peer listener and the SDK socket;
- it runs the native Meiva loop in-process (`invocation/host_native.py`) and writes its
  checkpoints into the same `agent.db` as its own projection rows;
- it forks every `execute_code` child directly, and every script schedule runner.

#9898 deleted the old exec-host service and its memory guard, so nothing limits the memory of
an `execute_code` run today.

Every agent also carries a placement generation and a signed placement chain:

- `placement_link` and `host_authority` in each `agent.db`;
- `generation` columns across the inbox, schedules, questions and the peer wire.

On 2026-12-18, every agent database on company-air (8019) and macbook-air (8024) was at
generation 0. Nothing can produce another value:

- the handoff command was deleted in #9743;
- `freeze_for_transfer` has no caller;
- `provision.py` refuses a non-initial placement.

More than 90% of those databases (7415 and 7832) exist only to route to a remote agent. So the
cluster pays for a transfer mechanism it cannot run.

The user's rulings for this work:

- **Each piece has one responsibility.** The host is the backend. The CLI is a thin front end.
  Every LM harness is stateless apart from its own record.
- **Code execution is a service of its own**, so that memory and CPU are managed in one place.
- **Agent transfer is supported, as one operation that either succeeds or fails.** A rare
  failure after the commit point gets a documented manual fix. There is no recovery machinery,
  no generation and no fencing token.

## Decision

### Components and stores

Each store has exactly one writer process.

| Component | Responsibility | Writes |
|---|---|---|
| Host (`host_runtime`), one per machine | The backend. It serves operator HTTP, `/mcp`, peer and `host-sdk.sock` over one `HostCapabilityService`. It owns the registry and each agent's `host_node`, the inbox, routing, projection, harness supervision, schedule timing, and the stop records and System Notes | `host.db`, every `agent.db`, the other host stores under `state/` |
| Execution Host (`meiva_exec`), one per machine | Spawns, limits, accounts for and kills *units*: `exec_run` for one `execute_code`, and `schedule_run` for one script schedule occurrence | nothing durable |
| Harness process, one per active agent, a host child | Runs one agent's LM loop: Claude Code, Codex, Antigravity, or `meiva_harness` (ours) | only its own record: the CLI transcript, or `state/agents/<uuid>/meiva_harness.db` |
| Exec child / schedule runner, a child of the Execution Host | Runs code, writes its result file, and calls the host back over `host-sdk.sock` | its result or outcome file |
| CLI | Parses arguments, loads the host-local token, calls host HTTP and formats the output | nothing |

The host reads harness records read-only in order to project them. No process other than the
host opens `host.db` or `agent.db`.

### Execution Host

- **One per machine.** It is the only spawner of `execute_code` children and schedule runners.
  The host's local spawn path and its schedule spawner are deleted. Exactly one path remains.
- **Shape.** The recommended shape is a direct child of the host, connected by an inherited
  socketpair. **This is awaiting the user's confirmation, and E1, E2 and S1 are blocked on it.**
  The alternative is a launchd or systemd service of its own.
  - With the child shape, units cannot reach the control channel, because there is no
    filesystem socket.
  - The release and the TCC identity are always the host's.
  - The cutover is unchanged.
  - The SDK's ancestry check keeps working, because exec children still descend from the host.
- **How a harness submits.**
  - At spawn, the host gives each harness its own connection to the Execution Host. The
    connection fixes the agent, and the host authorizes by creating it.
  - The harness submits runs and streams their output itself.
  - The host registers each child pid for SDK calls before the child is released into user
    code.
- **Memory and CPU on macOS.**
  - XNU enforces neither `RLIMIT_AS` / `DATA` / `RSS` nor an unprivileged memorystatus limit.
  - Memory budgets are enforced by sampling `phys_footprint` per unit domain, with
    `memory_pressure.footprint()`, and killing the domain. A pressure guard backstops it at
    `critical` and kills the largest unit above a floor.
  - CPU gets `nice` and `RLIMIT_CPU`, with the hard limit above the soft one.
  - Third-party CLI trees are measured for telemetry only.
  - Linux cgroup enforcement is built when a Linux host exists.
- **Accounting** is one telemetry event per unit. There is no table.
- **Restarts.** Units are bound to the host session. If the host restarts, every unit is
  cancelled after the graceful harness stop. If the Execution Host dies, each child's death
  watch kills its own group and in-flight units report `exec_lost`. There is no fallback spawn
  path.

### Native Meiva as a harness process

- The native loop moves to `meiva_harness`, a harness process like the third-party CLIs:
  - input arrives as Agent Runtime Protocol frames on stdin;
  - live frames leave on stdout;
  - its record is `meiva_harness.db`.
- **Lifetime.** The process starts on the first deliverable input and exits once its queue has
  drained (accepted).
- **What the host keeps.** Admission-free delivery with a record check, the graceful stop and
  the projection, as in [external harness CLIs own their truth](../2026-12-18-external-cli-owns-its-truth.md).
- **What moves to the host side.** Input shaping (quotes and uploads) happens on the host before
  delivery.
- **What is deleted.** The native admission, claim and stop-journal machinery.
- **Checkpoint migration** is a two-phase move at host boot (accepted):
  1. Copy every agent's checkpoint tables and verify them, before the host serves. An automatic
     rollback is still safe at this point.
  2. Drop the old tables. A later manual rollback then fails loudly instead of silently resuming
     stale state.

### Placement generations are deleted

- **Ownership.** An agent's host is one registry field, `host_agent_registry.host_node`. A
  remote agent is a registry route row only, with no `agent.db`.
- **Writes.** A host writes an agent only when `host_node` is itself, the agent is `active`, and
  the writer fence holds.
- **Inbox key.** The inbox is keyed by `(agent, inbox_id)`.
- **Routing** uses `host_node`. A stale caller gets `not_home`, refreshes once and retries.
- **Deleted.** The placement chain (BIRTH, ORIGIN, HANDOFF and RECOVERY links,
  `PlacementPrefix`, the `meiva.placement.v1` wire), the `relinquished` and `directory_only`
  statuses, and every `generation` column, wire field, flag and parameter.
- **Kept.** The signed membership log.
- **Rollout.** Peers deploy one host at a time, so the change ships as three releases:
  1. R1: add a nullable `host_node`. Routing and write checks read it. Receivers accept a
     missing `generation`, or 0. Senders still send 0.
  2. R2, once every host runs R1: senders omit `generation`, and births stop writing the chain.
  3. R3, once every rollback target is at least R2: drop the tables and columns, and delete the
     route databases.

### Agent transfer

Transfer moves one bundle and commits at a single point. Path rehoming relocates files and
rewrites nothing.

- **The bundle.** It is derived from code:
  - `agent.db` and `meiva_harness.db`, as backups;
  - `state/agents/<uuid>/schedule-runs/`;
  - the workspace, including uploads and schedule work directories;
  - the agent's CLI session records, with their bytes unchanged:
    - the Claude transcript is moved into the slug directory that the target workspace's path
      determines;
    - the Codex rollout keeps its date path;
  - the registry row, re-derived for the target's paths;
  - the agent number;
  - the runtime pin.
- **Not in the bundle.** Shared provider homes and credentials, the Codex index databases (the
  CLI rebuilds them from the rollout), vault Memory, process fences, PTYs, birth reservations
  (re-minted on the target), caches and history.
- **Evidence.** Probes with Claude Code 2.1.322 and Codex 0.166.0 resumed relocated sessions
  from a different user's path with their memory intact, without rewriting any embedded path.
- **Antigravity** could not be probed in isolation. Its agents are refused until the T0 probe
  passes.
- **Steps:**
  1. Drain the source. Freezing is a compare-and-set, so only one transfer runs per agent.
  2. Stage on the target and verify the manifest.
  3. Commit on the source, in one `host.db` transaction that asserts `agent.db` is unchanged
     since staging and sets `host_node` to the target.
  4. Activate on the target. Activation never overwrites an existing registry row, and it is
     serialized with `transfer.abort`.
  5. Archive the source copy unmodified.
- **If anything fails before the commit,** the source keeps the agent.
- **If something fails after the commit,** neither host writes the agent until the operator acts.
  The runbook re-sends activate, or abandons the transfer by hand on the source. Abandoning
  requires the target to answer `aborted` first.

### Deploy-time database writes

- **The cutover no longer writes `host.db` while the old host serves.** It used to, through
  `host registry import`.
- **Deleted:** `host registry import/shrink/export` and `host token-file`. Before deletion, all
  four hosts are checked for a roster key in `host.json` and for an unfinished token rename.
- **Runtime operator actions** go through the host HTTP API.

## Alternatives rejected

- **An Execution Host per agent.** It needs about 600 processes, and none of them sees the
  machine.
- **Units that survive a host restart.** This needs a durable unit ledger in the Execution Host,
  which would be a second writer, plus an attach protocol. All of that only covers a rare host
  crash.
- **Keeping the harness exec path local to each harness.** Memory and CPU would then not be
  managed in one place.
- **Restricting the user's code with `RLIMIT_AS` / `DATA` / `RSS` on macOS.** XNU refuses or
  ignores these limits.
- **A transient environment marker to find escaped processes.** It means a full process-table
  scan every second, and platform binaries expose no environment to it.
- **`pressure_stop` for CLI trees.** Hosts that stay at `critical` pressure for hours would see
  their large CLIs interrupted in a loop.
- **Keeping placement generations "for transfer".** Transfer can be atomic without them. The
  failure they guard (a vanished source mid-transfer) is out of scope by the user's ruling.
- **Two-step generation removal.** R0 receivers require `generation`, so senders cannot drop it
  until every host runs R1. Readers must not need the chain before births stop writing it.
- **Rewriting embedded paths in transferred transcripts.** The probes show resume works without
  it. A rewrite would also break byte offsets.
- **A fresh session with a continuation note,** or a host-independent workspace path. The user
  chose relocation.

## Consequences

- **Implementation plan.** Each PR leaves production working:
  - **X1:** remove the exec-host residue.
  - **W1:** delete the deploy-time writers.
  - **G1 → G2 → G3:** placement releases R1 → R2 → R3. Each waits until the previous one is
    live on all four hosts.
  - **E1:** the Execution Host, which deletes the local spawn path. **E2:** macOS budgets and the
    guard. **S1:** schedules run through the Execution Host. All three wait for the shape
    confirmation.
  - **N1:** `meiva_harness` and the checkpoint move.
  - **T0:** the Antigravity relocation probe.
  - **T1:** transfer, after G1 and N1.
- **Linux.** A Linux host gets cgroup enforcement in its own change.
- **Docs.** `base/cluster/docs/peer-contract.md` and the host-local handoff document are
  rewritten when G1–G3 land. Until then they describe the old design.
- **Transfer and old backups.** After a transfer, restoring a `host.db` or `agent.db` backup
  older than the transfer can create two hosts for one agent. The runbook says so. There is no
  automated detection.
