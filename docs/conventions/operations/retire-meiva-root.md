# Retiring the legacy meiva_root and `~/.meiva/source`

State as of 2026-12-17 (read-only survey of macmini, macbook-air, company-mini, company-air). The `meiva_root` application code was deleted from the repository in #9898, but the processes started from `~/.meiva/source` keep running until they are stopped on each machine.

## What runs today

On macmini, macbook-air and company-mini the process tree is the same:

```
MeivaPermissionsHelper (launchd; its RootKeeper is the parent)
└─ ~/.meiva/source/.venv/bin/python -m services.supervision.meiva_root   (6 days up)
   ├─ services.agent_runner.pty_sessions.daemon          (legacy home ~/.meiva, 0 sessions)
   ├─ meiva_cloudflared ...service_declaration.daemon    → cloudflared tunnel run (macmini, macbook-air)
   └─ meiva_tailscale  ...service_declaration.daemon
```

company-air has no `meiva_root`. `com.meiva.autostart` is retired, so after a reboot the helper's RootKeeper no longer finds a seed and root does not come back.

## What stopping meiva_root loses

| Child | What it did (from the deleted code) | Lost on stop | Owner afterwards |
|---|---|---|---|
| `meiva_root` itself | Restarted its children, wrote health/diagnostic events, ran the legacy roster | The legacy roster and its events. Nothing in `~/.meiva/host` reads them. | host_deploy (`io.meiva.host.<node>.*` units) |
| pty_sessions daemon (legacy home `~/.meiva`) | PTY sessions under the legacy home | Nothing: `pty-sessions.json` holds 0 sessions on all three machines, and the host's own `io.meiva.host.<node>.sidecar.pty-sessions` (home `~/.meiva/host`) serves all agents | the existing sidecar |
| `meiva_cloudflared` | Only spawns and keeps alive `cloudflared --config ~/.cloudflared/config.yml tunnel run` (adopts an external tunnel process instead of starting a second one); a unix-socket ping for the root's probe | The tunnel process, which is the public ingress (`meiva.` and `ava.` hostnames) on macmini and macbook-air. company-mini has no tunnel config; the daemon idles there. | The cloudflared sidecar from #11582 |
| `meiva_tailscale` | Every 30 s runs `tailscale status --json`; if `BackendState != Running` it opens Tailscale.app (macOS) and runs `tailscale up`; a unix-socket ping | Auto-recovery of a stopped or logged-out tailnet. It does not configure `tailscale serve`/`funnel` and does not renew certificates: the serve rules (macmini `:19527`, macbook-air tcp `:8767`, company-mini `/` and `/popmart-a-case`) live in tailscaled and persist. It never runs `tailscale down` on exit. | Proposal below |

Stopping root does not stop an adopted cloudflared: the daemon never kills an external tunnel on exit, but it does terminate a child it spawned itself. On macmini and macbook-air cloudflared is a child of the daemon, so it dies with it. Hence the order below.

### Replacements

`meiva_root` is not a launchd job. The permissions helper (`com.meiva.permissions-helper.*`, a launchd job that stays) holds the root seed (`~/.meiva/run/meiva-root/seed.json`) and keeps the root alive; the only durable stop is the helper's `root_stop`, which stores a stop intent. Everything the root still runs has a host_deploy-managed replacement:

| Root child | Replacement | Installed by |
|---|---|---|
| `pty_sessions` daemon (legacy home) | `io.meiva.host.<node>.sidecar.pty-sessions` (already running everywhere) | `cutover_bootstrap` |
| `meiva_cloudflared` | `io.meiva.host.<node>.sidecar.cloudflared` with its own `config.yml` under `<host_home>/cloudflared` | `single_origin` switch |
| `meiva_tailscale` | `io.meiva.host.<node>.tailscale-keeper` (30 s one-shot, writes `run/tailscale-state.json`, reported in `/healthz`) | `tailscale_keeper --apply` |
| memory search / indexer / embeddinggemma, LGTM, otel-collector (`stand-down` already stopped these under the root) | `io.meiva.host.<node>.sidecar.*` from the fleet config `services` block | `cutover_bootstrap` |

The stop itself is `python -m scripts.host_ops.host_deploy.retire_root` (dry run by default). It refuses while a duty has no replacement (pty sidecar, fresh keeper state on a host with Tailscale, the managed cloudflared job on a host with a tunnel), backs up the seed (0600, under `<host_home>/state/backups/retire-root-<run id>/`), stops the root through the helper, verifies that no root process remains and the replacements are still loaded, and re-seeds the root if any check fails. A host with no root, or one already durably stopped, is a no-op.

The old tunnel is a child of the root, and the single-origin switch refuses while a `cloudflared` process runs outside its managed job. So on a host with a tunnel the public hostname is down from the root stop until the switch finishes: run `retire_root --accept-tunnel-gap --apply` and the single-origin `--apply` back to back. Copy the old config's Cloudflare Access team and audience tags and `protocol` into the fleet config `cloudflared` block (`access_team`, `access_aud`, `protocol`), or the new tunnel drops the connector-side Access check.

## Remaining users of `~/.meiva/source`

| Machine | User | Kind | Disposition |
|---|---|---|---|
| macmini, macbook-air, company-mini | `meiva_root` (+ company-mini's short preflight interpreter child) | process | stopped by this runbook |
| macmini | `com.meiva.agent312-ring-ensure` (plist present, not loaded; interpreter is the source venv, script `~/.meiva/workspaces/312/watchers/ring_ensure.py` imports `meiva`) | LaunchAgent | agent #312 B-class task, unconfirmed: re-home to the host release venv (`~/.meiva/host/current/.venv/bin/python3` with `PYTHONPATH=~/.meiva/host/current`) or retire |
| macmini | `~/.meiva/bin/admission-run` (execs the source venv and the source copy of `scripts/host_ops/admission_run.py`) | script | point at `~/.meiva/host/current` |
| macmini | `~/.meiva/bin/pool-unlanded-scan.sh` (its plist is already `.retired`) | script | delete with the retired plist |
| macbook-air | `~/.local/bin/meiva` -> `~/.meiva/source/.venv/bin/meiva` | PATH link | macbook-air still runs `rel-af7b528a66`, which has no `bin/meiva`; activate a release containing #9901 so the link follows `current` |
| company-air | `~/.meiva/bin/air-run-heavy` (shebang source venv python; imports `psutil`) | script | shebang to the release venv |
| company-mini | `~/bin/cm-suy-refresh.py`, `~/bin/cm-pin-node.py` (shebang source venv python; import `yaml`; not scheduled in launchd or cron) | scripts | shebang to a venv that has `pyyaml`, or retire |
| all | `~/.claude/shell-snapshots/*` and `~/.codex/staging/**/source/**` | transient snapshots / repo copies | not users; ignore |

No cron entries, shell rc lines or `/Library` daemons reference the path on any of the four machines. The `com.meiva.3230.*`, `1818-*` and `6111` jobs from the earlier inventory no longer reference the source venv.

## Order

Per machine, one cutover at a time (company-mini has no tunnel, then macbook-air, then macmini). Every command takes `--config <fleet.json> --targets <host>`; dry run first, then `--apply`.

1. Deploy a release containing `retire_root` and `tailscale_keeper` (the `cutover_bootstrap` run that also installs the `services` sidecars).
2. `python -m scripts.host_ops.host_deploy.tailscale_keeper --apply`; check `run/tailscale-state.json` is fresh.
3. `python -m scripts.host_ops.host_deploy.retire_root` (dry run). It must print `"action": "stop"` with no `blocked`.
4. Hosts with a tunnel: `retire_root --apply --accept-tunnel-gap`, then immediately `python -m scripts.host_ops.host_deploy.single_origin --apply` (then `--apply --phase retire` for the old httpd labels once the public hostname answers). Hosts without a tunnel: `retire_root --apply`.
5. Verify (below).
6. After all machines are done and the users in the table above are re-homed, delete `~/.meiva/source` (keep a tarball under `~/.meiva/backups` for one release cycle).

## Verify

- `retire_root` (dry run) reports `"action": "none"`; `root_status()` reports `state: stopped`, `stop_requested: true`; no `services.supervision.meiva_root` process.
- Public ingress: `curl -fsS -o /dev/null -w '%{http_code}' https://<public hostname>/` answers as before; `pgrep -fl 'cloudflared.*tunnel run'` shows the sidecar's process, not a child of root.
- PTY: open a terminal through an agent; `io.meiva.host.<node>.sidecar.pty-sessions` is the only `pty_sessions.daemon` left.
- Tailnet: `tailscale status` is `Running` and the serve rules are unchanged (`tailscale serve status`).
- `curl -fsS http://127.0.0.1:8280/healthz` (host) is unchanged.

## Roll back

`retire_root --apply` rolls back by itself when its verification fails. Later: `retire_root --rollback <run id> --apply` re-seeds the root from that run's seed backup, which clears the stop intent and respawns it (this needs `~/.meiva/source` intact, which is why it is deleted last). After a single-origin switch, roll that back first (see `scripts/host_ops/docs/single-origin.md`): the root's own cloudflared watchdog would otherwise run beside the managed job. If only the tunnel is affected, start `cloudflared --config ~/.cloudflared/config.yml tunnel run` by hand.
