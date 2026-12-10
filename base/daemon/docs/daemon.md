# Daemon contracts

`base/daemon/` owns shared daemon HTTP transport, health, shutdown contracts and schedule vocabulary.
Its component nodes describe the current contracts and implementation.

`ServiceEndpoints.from_boot(config, runtime=...)` constructs a daemon endpoint
table from a required configuration owner and runtime directory. Port fields
remain live until each table is built; an existing table retains its captured
values. The registered health-port resolver owns default ports and unknown-name
failures for both this factory and the remaining legacy `from_settings` roots.
The factory does not create a boot or infer a home. Process roots own runtime
directory creation at their existing pidfile/health resource decision.

When a daemon health response matches the requested name and home but its
pidfile is missing, the existing DOWN verdict includes the local port's
listener PIDs, process names and executable paths. Listener discovery uses
`base.cluster.port_preflight.strict_listeners_on`; unavailable discovery leaves
the diagnostic as `listening: unknown`. This enrichment does not establish
ownership or change restart eligibility. Other probe outcomes do not perform
the listener lookup, and the root failure-state signal retains the detail.

`cancel_and_drain(runner, interrupted_by=...)` cancels one snapshot of loop tasks
and joins one retained gather. A caller may identify the exact `KeyboardInterrupt`
it already caught: a TaskGroup replay of that same object resumes the existing
join without cancelling cleanup again. Another interrupt, `SystemExit`, and
unknown loop failures still propagate. The default `None` consumes no replay.
Ordinary cleanup exceptions retain their identities in the returned failure
list; callers report them and choose their error exit code. No executor join or
new cleanup deadline is introduced. A caller reaches `hard_exit` only after this
drain returns and its other owned cleanup has completed.

## Documented components

- [Settings-free daemon HTTP transport](http-transport.md) — Settings-free daemon HTTP transport.
- [Completion Notice Vocabulary](../schedules/docs/completion-notices.md) — Completion Notice Vocabulary.

## Loop liveness ownership

`LoopProgress` and `LivenessGroup` require the caller's existing `Timers` port.
A group shares its timer with every loop it registers. Service composition roots
supply `SYSTEM_TIMERS`; deterministic tests supply `ManualTimers` and advance it
between completed units. No default argument captures a monotonic function at
import time. A completed unit refreshes progress, while a permanent wedge stays
failed even after another beat. Wall-clock success/error timestamps retain their
existing owner and are separate from monotonic staleness.

Endpoint tests use real `ConfigBoot` values and a clean child environment for
legacy settings roots. Health-probe tests serve real loopback HTTP, malformed
status lines and actual pidfile errors, so the public fail-closed wrapper and
its narrow inner parser are exercised together. A temporary Git repository
advances after the loaded image is captured to prove health responses retain the
process image, including an explicit unknown image; probes report that evidence
without treating checkout changes as an unhealthy daemon.

`run_until_shutdown` owns the serving loop of the backup scheduler, memory
indexer, labeler, events maintenance, TTL reaper, delivery watchdog, heartbeat,
and schedule manager. SIGTERM and SIGINT share one stop request. The loop
queues cancellation after the current callback, allowing health connection
detach to update the server's connection count. Subsequent stop signals
leave cleanup running. The handlers remain installed through the drain and
hard exit. An interrupt that escapes loop-managed cleanup reports a failed
shutdown. Callers keep their resource cleanup and exit-code policy. The
runner stays open so a wedged executor cannot delay process exit.

`sigterm_requests_exit` delivers the request on the loop. The request callback
must be idempotent, since more signals can arrive during cleanup. The context
restores the preceding handler on normal return and ignores later SIGTERM once
it has received a stop signal.

## Per-item isolation in scanning loops

A loop that walks durable records (the agent host's usage and publication
workers, record recovery) runs each record under `round_loop.isolated_item`. A
record's own exception is logged with its reason, and the pass moves on to the
next record. The record keeps its durable pending state, so a later pass retries
it. Only `INFRASTRUCTURE_ERRORS` (an unreachable database or a broken connection)
leave the item; the loop then defers the whole pass. Without the isolation one
poison record escapes into the host's `TaskGroup`. The restarted process scans
into it again within a minute, which loops forever whether the scan cursor is in
memory or persisted. The supervisor's stable-run window (`HealthConfig.stable_run_s`)
bounds a crash loop that still gets through.

Where a worker's records are ordered, the item is the ordered batch. The agent
host's publication effects of one agent settle in order, and the first failure
stops that agent's batch, so a later publication never lands ahead of an earlier
one. The effects already settled are acknowledged before the failure propagates
to the item, so the next pass does not settle them again.
