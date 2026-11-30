# Heartbeat — Gateway Liveness and Completion Notices

The gateway runs `python -m services.wake.heartbeat.daemon` under root supervision. Its independent health trackers cover the liveness probe and the completion digest. Agents wake from delivered events and explicit [Schedules](../../../gateway/schedules/docs/schedules.md).

## Cluster liveness

- **Mounted-console liveness**: the one-minute machine/lease pass keeps lifecycle
  intent and reachability separate in `agents_meta.status` / `liveness_state`.
  `machine_probe.consecutive_failures` counts failed probes until recovery,
  and each failed probe of an unpaused rollout target emits a
  `machine_probe_failed` event (machine + `consecutive_failures`) — the signal
  the Grafana "machine offline" rules grade (grace window, WARNING -> ERROR).
  A paused machine is not a target, so it emits nothing.
  A machine that answers the probe while reporting its agent host as not running
  (`agent_host_online` false; unknown is never a signal) emits one
  `machine_agent_host_down` event per pass — the signal `meiva-ops-agent-host-down` grades.
  Edges entering or leaving `offline` publish the canonical `agent_updated`
  snapshot after commit, so the existing frontend fold updates immediately;
  `unknown → online` is not broadcast because both render online and a
  fleet-sized first-pass burst would carry no visible change.
- **Forgotten stop**: the same pass reports a host whose announced `meiva stop`
  outlived its maintenance window — see
  [Stopped-too-long signal](heartbeat-stopped-too-long.md).

The liveness pass derives each agent's state from machine reachability.
It runs once at start, then every `LIVENESS_PASS_INTERVAL_S`, and it also records
one `machine_status_snapshot` row for every unpaused agent-runner (targets, staging
and stopped hosts alike); judging and the failure signal stay with the rollout targets.
The gateway's roster read renders from those rows (`gateway/cluster/roster/snapshots.py`)
and dials inline only a missing or stale one (`?fresh=true` dials everything).


## Liveness test boundary

The liveness and probe-failure tests in `services/wake/heartbeat/tests/` use
real database merges with injected probes. Seeded failure-count cases call the
merge directly so a successful probe cannot reset their setup. Event assertions
cover offline edges and the silent `unknown` to `online` transition. Paused-machine
exclusion is proved by probe calls, absent probe rows and absent events; the
fixture's endpoint is never dialed. The timeout case checks the configured
12-second argument, not elapsed timeout enforcement or live ops reachability.

## Process composition

The heartbeat executable and standalone station probe each capture one loaded
image and retain their own `CodeVersion` / `ProcessDbGate`. Work and telemetry
factories share the entry's gate. Heartbeat health reports the same captured
image; the station probe passes its factory into `resolve_target(database=...)`
and keeps the configured-target no-op and fail-open lookup/probe boundaries.
The heartbeat root also retains one lazy `MachineIdentity` and supplies it to
its work loops and telemetry; its database factory borrows the same owner's
`host` reader without resolving it before a direct-host operation needs it.

The service entry retains its prepared `ConfigBoot` and resolved unit runtime
path. Endpoint and pidfile operations borrow those inputs through
`ServiceEndpoints.from_boot`; each original lookup reads the same live view.
The work and logging database factory calls `db_config_from_boot` at each
handle creation and retains the entry's gate and lazy machine host reader.
Schema checks, health-before-pool ordering and shutdown stay at their original
boundaries. Business-specific configuration slices keep their existing readers.

Station config, authenticated outcomes and fail-open policy: [Station probe](../../wake/heartbeat/docs/station-probe.md).

Hourly receipt windows, required clock inputs and digest failures: [Completion digest rounds](../../wake/heartbeat/docs/completion-digest.md).

Live probe configuration and committed edge announcements:
[Liveness probe inputs](../../wake/heartbeat/docs/liveness-inputs.md).
