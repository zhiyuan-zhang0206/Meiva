# After a rollout

Read this reference only for the task or mode selected by the skill entrypoint.

The `meiva update --all` table (`NODE`, `ENDPOINT`, `STATUS`, `DETAIL`) and summary line
are the verdict. `STATUS` is `active` for a host that passed; `stage_failed` (nothing was
activated anywhere), `activate_failed`, or `skipped` (the local host, after a remote
failure) otherwise. `--json` adds each host's `current_release`, `previous_release`,
`restarted_services`, `restarted_bridges` and `error` under `data`. A failed host stays
where it stopped. For a host that did not end `active`, or when you suspect a host runs
stale code:

- `meiva fleet status` shows each host's health, its selected release and the commit its
  `meiva-root` loaded.
- `~/.meiva/host/state/deploy-runs/<release_id>.json` on the host records the activation
  result, the restarted services and the service that failed.
- `curl -fsS localhost:18281/healthz` checks the host.
- `tail ~/.meiva/host/logs/host.jsonl` shows what the host logged after the restart
  (`agent-host.err.log` holds only why the host ended and crash output; `meiva-root.err.log` holds the root's).

The repository has no rollback code or command. To recover a host by hand, follow the manual
recovery in `docs/conventions/runbook.md` (an out-of-repo procedure), or fix the cause in a new
commit and run `meiva update --all` again.
