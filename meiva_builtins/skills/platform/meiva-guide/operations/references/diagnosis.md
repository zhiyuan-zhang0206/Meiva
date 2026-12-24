# Production diagnosis playbooks

Read this reference only for the task or mode selected by the skill entrypoint.
User instructions and user-authorized maintenance windows take precedence over the
default cautions below ([operations](../SKILL.md)).

## Observe first

Before the per-symptom checks below, establish what the host recorded for the affected
agent or service in the window: the agent's timeline, then `~/.meiva/host/logs/host.jsonl`
(the host's log) on the host that runs it, filtered by `agent` or `trace_id`
([troubleshooting](../../troubleshooting/SKILL.md)). Only then read `lsof`, `ps` and
`agent-host.err.log` (why it ended, and its crash output); a check that finds nothing in one file does not show
the thing did not happen.

Host surfaces to probe (`agent_host`, `invocation.host_runtime`): `:8280` browser HTTP
(`/api/*` and the web console), `:18281/healthz`, `:18283/root/v1/status` (`meiva-root`; `meiva fleet status`), `:8290/login`
(web). Records: `~/.meiva/host/state/host.db` and `state/agents/<uuid>/agent.db`, opened
read-only (`mode=ro`) for diagnosis ([cluster-data](../../cluster-data/SKILL.md)).

## Diagnosis playbooks

Each playbook: symptoms, checks, likely causes, response. Sizes and dates are illustrative.

### Disk / storage bloat

- Symptoms: disk alarm, slow queries, a large `state/` directory.
- Checks: `df -h`; `du -sh ~/.meiva/host/state/agents/*/agent.db* | sort -h`
  (a large `-wal` file means checkpoints are not completing); old release directories;
  orphan worktrees.
- Causes: a long-lived agent's `agent.db`, an unbounded WAL, accumulated
  releases, leftover worktrees or dev homes.
- Response: prune old releases with `host_deploy host prune` / `web prune`; remove
  verified-obsolete worktrees and backups. Deleting data needs user approval unless the
  user already authorized the cleanup.

### Memory / heap growth

- Symptoms: OOM kills, agent processes growing, slow respawns.
- Checks: RSS per process (`ps -eo pid,rss,lstart,command`); which agent's process;
  recent turns for that agent (`meiva agents timeline <agent_id>`).
- Causes: a hot loop holding state, a leak in a long-lived daemon.
- Response: attribute the exact consumer and use the smallest lifecycle operation that
  fits. Verify actual progress afterward.

### Something beside the core is degraded

- Symptoms: `meiva fleet status` says `degraded`; the web page, peers, background shells, schedules or
  one Agent does not work while the rest does.
- Checks: the `does not work:` lines, or `side_services` and `unstarted_agents` in
  `:18281/healthz`; `Side service ... is degraded` in `logs/host.jsonl` has the traceback.
- Causes: a taken port, a database file that cannot be opened or is of another release.
- Response: remove the cause. A side service comes back by itself within seconds; an Agent that was
  left out starts at the next restart of the Host. Its data is untouched.

### Connectivity / port conflicts

- Symptoms: host will not start, `:18281/healthz` refused, a peer shows offline while
  Tailscale is up. Only the control port `:18281` keeps a host from starting; a taken browser or peer
  port is degraded.
- Checks: `lsof -nP -iTCP:8280 -iTCP:18281 -iTCP:18282 -iTCP:8290 -sTCP:LISTEN`;
  `tailscale status`; the tails of `logs/host.jsonl` and `logs/agent-host.err.log`; `meiva fleet status`.
- Causes: a stale or duplicate process holding a port, an unloaded LaunchAgent, a peer
  asleep or off the tailnet, a signing-key or bearer-token mismatch (`meiva.token`).
- Response: kill the stale process by exact PID, `launchctl kickstart` the host unit,
  or wake / reconnect the peer.

### Process issues

- Symptoms: a service dying in a loop, respawn fights, a stale process after a rollout.
- Checks: `launchctl print gui/$UID/<label>`; process start times against the deploy
  completion time; the `logs/host.jsonl` and `logs/agent-host.err.log` tails.
- Causes: a crash loop from bad config, a duplicate unit, a process that kept running old
  code across a deploy.
- Response: fix the cause shown in the log; restart the exact unit through launchd or
  `host_deploy`; remove the stale unit completely rather than only its directory.

### Schedules not running

- Symptoms: a scheduled job silently missed, a schedule in `error`.
- Checks: `meiva schedules ls`, `meiva schedules runs <name>`,
  `meiva schedules logs <name>`; `schedules` and `schedule_runs` in `host.db`
  (an agent's own schedules are in its `agent.db`).
- Causes: the schedule's host is offline, its script failed (the run is `failed`, or
  `interrupted` when the host restarted), or its last fire was refused (`last_error`).
- Response: fix the script or host, then `meiva schedules start <name>` (or `run-now`)
  and confirm the next fire and its downstream effect.

### Message delivery stalled

- Symptoms: a message to an agent stays unanswered.
- Checks: the target agent's status and machine (`meiva agents ls --query <id>`); whether
  that host answers `:18281/healthz`; the target's `agent.db` inbox read-only.
- Causes: the target machine is offline or its host is down; the agent's own turn is
  stuck.
- Response: if the machine is offline, wait for its return; if online but stuck,
  inspect the agent's recent turns (`meiva agents timeline <id>`). Do not resend from
  the user side: that duplicates.
