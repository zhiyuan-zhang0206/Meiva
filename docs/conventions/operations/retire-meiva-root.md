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

### Tailscale proposal

Tailscale.app keeps the desired state ("want running") across restarts, so the watchdog only matters after a manual `down`, an expired key or a crashed tailscaled. Smallest replacement: a single-shot job (`python -m ... --once` around the existing pure `reconcile_tailscale_once`) rendered by host_deploy as a launchd unit with `StartInterval=30`, same config keys. If that is judged too much machinery, accept the loss and rely on `tailscale status` in the fleet health probe; all four nodes are `Running` today. Decision needed from the operator before root is stopped on company-mini (its tailscale serve is the only route to the staging UI).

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

1. Land #11582 and activate it on macmini and macbook-air. Check that the cloudflared sidecar runs its own `tunnel run` (a second connector on the same tunnel is fine) and that both public hostnames answer.
2. Decide the tailscale replacement (above) and deploy it, or record the accepted loss.
3. Per machine, stop the root through its owner so the RootKeeper records a durable stop intent. A plain `kill` is read as a crash and the helper restarts it after 20 s:
   ```
   PYTHONPATH=~/.meiva/host/current ~/.meiva/host/current/.venv/bin/python -c \
     'from base.host.permissions_helper.client import PermissionsHelperClient as C; \
      print(C("~/.meiva/run/permissions-helper.9223.sock").stop_root())'
   ```
   (expand `~`; `root_status()` is the read-only form). Stopping root also stops its children: the legacy pty daemon, the cloudflared watchdog and tailscale watchdog.
4. Verify (below). Do one machine at a time: company-mini (no tunnel), then macbook-air, then macmini.
5. After all three are stopped and the users in the table are re-homed, delete `~/.meiva/source` (keep a tarball under `~/.meiva/backups` for one release cycle).

## Verify

- `root_status()` reports `state: stopped`, `stop_requested: true`; no `services.supervision.meiva_root` process.
- Public ingress: `curl -fsS -o /dev/null -w '%{http_code}' https://<public hostname>/` answers as before; `pgrep -fl 'cloudflared.*tunnel run'` shows the sidecar's process, not a child of root.
- PTY: open a terminal through an agent; `io.meiva.host.<node>.sidecar.pty-sessions` is the only `pty_sessions.daemon` left.
- Tailnet: `tailscale status` is `Running` and the serve rules are unchanged (`tailscale serve status`).
- `curl -fsS http://127.0.0.1:8280/healthz` (host) is unchanged.

## Roll back

The durable stop intent lives in `~/.meiva/run/meiva-root/intent`. To bring root back, clear the intent and re-seed the helper (`seed_root`) with the previous config from `~/.meiva/run/meiva-root/seed.json`; this needs `~/.meiva/source` intact, which is why it is deleted last. If only the tunnel is affected, start `cloudflared --config ~/.cloudflared/config.yml tunnel run` by hand.
