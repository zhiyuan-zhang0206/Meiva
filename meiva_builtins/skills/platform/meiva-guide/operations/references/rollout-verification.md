# After a rollout

Read this reference only for the task or mode selected by the skill entrypoint.

The `fleet` command's per-host result (`ok`, `rolled back`, `failed`) is the verdict: it
commits only when every host passed its health check on the new release. For a host that
did not end `ok`, or when you suspect a host runs stale code:

- `python -m scripts.host_ops.host_deploy status` on the host shows its current and
  previous releases; `inspect <release_id>` shows the per-stage timings, and the raw
  record is `~/.meiva/host/state/deploy-runs/<release_id>.json`.
- `curl -fsS localhost:18281/healthz` and `curl -fsS localhost:18282/host-local/deploy-status`
  (the release id it reports must match) check the host and its deploy endpoint.
- `tail ~/.meiva/host/logs/host.jsonl` shows what the host logged after the restart
  (`agent-host.err.log` holds crash output only).

To recover a host by hand, fix the cause and re-run `fleet`, or point `current` back at
`previous` with `host rollback` on that host.
