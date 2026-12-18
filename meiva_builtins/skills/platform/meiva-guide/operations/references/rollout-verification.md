# Verifying an authorized rollout

Read this reference only for the task or mode selected by the skill entrypoint.

A release symlink that looks aligned is NOT enough: `status` reads the `current` link, not
the code a running process loaded. After every rollout, verify:

1. **Deploy record.** The cutover prints one JSON report for the run; on each host,
   `~/.meiva/host/state/deploy-runs/cutover-<release_id>.json` records whether that host's
   cutover finished (`"ok": true`) or why it rolled back. Confirm every target reports `ok`.
2. **Health.** On every node: `curl -fsS localhost:18281/healthz`,
   `curl -fsS localhost:8280/healthz` (the commit it reports must match), and
   `curl -fsSI localhost:8290/login` for the web unit.
3. **Process start times match the deploy completion time**: `ps -eo pid,lstart,command |
   grep agent_host`. A process started before the rollout window runs stale code.
4. **Logs are quiet.** `tail ~/.meiva/host/logs/agent-host.err.log` shows no repeating
   errors after the restart timestamp.
5. **Agents and schedules progress.** `meiva agents ls` shows the expected agents and
   machines; `meiva schedules ls` shows no new `error`; send one representative agent a
   message and confirm a turn completes. A merge or a skipped check is not proof of
   runtime health.
