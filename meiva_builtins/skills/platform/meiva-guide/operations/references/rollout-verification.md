# After a rollout

Read this reference only for the task or mode selected by the skill entrypoint.

The `meiva update --all` table (`NODE`, `ENDPOINT`, `STATUS`, `DETAIL`) and summary line
are the verdict. `STATUS` is `active` for a host on which everything works. `degraded` is a host
that is live on the new release while something beside its core does not work; a
`does not work:` line below it names each such thing and its reason, and the summary line names the
host. Read these lines: the command exits zero. The Host tries its side services again by
itself (`meiva fleet status` shows when they work); an Agent it left out waits for the next
restart of the Host. `STATUS` is `stage_failed` (nothing was
activated anywhere), `activate_failed`, or `skipped` (the local host, after a remote
failure) otherwise. `--json` adds each host's `current_release`, `previous_release`,
`restarted_services`, `restarted_bridges`, `degraded` and `error` under `data`. A failed host stays
where it stopped. For a host that did not end `active` or `degraded`, or when you suspect a host runs
stale code:

- `meiva fleet status` shows each host's health, its selected release and the commit its
  `meiva-root` loaded.
- `~/.meiva/host/state/deploy-runs/<release_id>.json` on the host records the activation
  result, the restarted services and the service that failed.
- `curl -fsS localhost:18281/healthz` checks the host's core. `side_services` and
  `unstarted_agents` in the answer say what does not work beside it.
- `unreachable` with `invalid ... response` means that the CLI is older than the host's `meiva-root`:
  run the command with the CLI of the newest release.
- `tail ~/.meiva/host/logs/host.jsonl` shows what the host logged after the restart
  (`agent-host.err.log` holds only why the host ended and crash output; `meiva-root.err.log` holds the root's).

The repository has no rollback code or command. To recover a host by hand, follow the manual
recovery in `docs/conventions/runbook.md` (an out-of-repo procedure), or fix the cause in a new
commit and run `meiva update --all` again.
