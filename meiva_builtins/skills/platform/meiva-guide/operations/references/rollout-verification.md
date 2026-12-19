# After a rollout

Read this reference only for the task or mode selected by the skill entrypoint.

The `fleet` command's per-host state (outcome `ok`, `failed` or `unconfirmed`, with `current`, `previous` and the
services restarted) is the verdict. A failed host stays where it stopped. For a host that
did not end `ok`, or when you suspect a host runs stale code:

- `python -m scripts.host_ops.host_deploy status` on the host shows its current and
  previous releases; `inspect <release_id>` shows the per-stage timings, and the raw
  record is `~/.meiva/host/state/deploy-runs/<release_id>.json`.
- `curl -fsS localhost:18281/healthz` and `curl -fsS localhost:18282/host-local/deploy-status`
  (the release id it reports must match) check the host and its deploy endpoint.
- `tail ~/.meiva/host/logs/host.jsonl` shows what the host logged after the restart
  (`agent-host.err.log` holds crash output only).

The repository has no rollback code or command. To recover a host by hand, follow the manual
recovery in `docs/conventions/runbook.md` (an out-of-repo procedure), or fix the cause in a new
commit and run `fleet` again.
