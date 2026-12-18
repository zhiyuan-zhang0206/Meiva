# Verifying an authorized rollout

Read this reference only for the task or mode selected by the skill entrypoint.

A release symlink that looks aligned is NOT enough: `status` reads the `current` link, not
the code a running process loaded. After every rollout, verify:

1. **Deploy record.** `python -m scripts.host_ops.host_deploy inspect <release_id>` shows
   the per-stage timings; the raw record is
   `~/.meiva/host/state/deploy-runs/<release_id>.json` with `<release_id>.events.jsonl`.
   A fleet rollout (`fleet --transport peer`) records every node; confirm each reached
   the final stage.
2. **Health.** On every node: `curl -fsS localhost:18281/healthz`,
   `curl -fsS localhost:8280/healthz`, `curl -fsS localhost:18282/host-local/deploy-status`
   (the release id it reports must match), and `curl -fsSI localhost:8290/login` for the
   web unit.
3. **Process start times match the deploy completion time**: `ps -eo pid,lstart,command |
   grep agent_host`. A process started before the rollout window runs stale code.
4. **Logs are quiet.** `tail ~/.meiva/host/logs/host.jsonl` shows no repeating errors after
   the restart timestamp, and `agent-host.err.log` (crash output only) no new traceback.
5. **Agents and schedules progress.** `meiva agents ls` shows the expected agents and
   machines; `meiva schedules ls` shows no new `error`; send one representative agent a
   message and confirm a turn completes. A merge or a skipped check is not proof of
   runtime health.
