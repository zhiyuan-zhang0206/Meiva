# Single-origin front door

One origin serves everything: the Agent Host browser port (`:18280`) answers `/api`, `/mcp`,
`/healthz`, `/oauth` and `/.well-known` itself and proxies every other path to the Next.js server,
which stays on loopback (`127.0.0.1:18290`). A managed `cloudflared` sidecar (`io.meiva.host.<node>.sidecar.cloudflared`, opt-in per host, not restarted by release diffs) is the only public ingress
and points every hostname at `:18280`. The client falls back across routes (loopback, Tailscale,
public HTTPS) in `ui/app`; it does not replace this ingress.

Opt in per host with a `single_origin` block in the fleet config (`browser_port: 18280`,
`web_port: 18290`):

```json
"single_origin": {
  "cloudflared": {"bin": "...", "tunnel": "...", "credentials_file": "...", "hostnames": ["..."]},
  "retire_labels": ["<old httpd routing launchd label>"]
}
```

Optional `cloudflared.access_team` plus `cloudflared.access_aud` (both or neither) render
`originRequest.access` (`required: true`, `teamName`, `audTag`) so the connector itself refuses any
request without a valid Cloudflare Access JWT; `cloudflared.protocol` (`auto`, `http2`, `quic`) pins
the transport. Copy both from the old tunnel config when migrating a Cloudflare Access protected
hostname, or the new sidecar silently drops that enforcement.

What the code does, `scripts/host_ops/host_deploy/single_origin.py`:

- `switch` edits the installed host and web plists in place (`--browser-port`, `--web-upstream-port`,
  web `--port`/`--gateway-port`/`--host 127.0.0.1`, `MEIVA_NODE_GATEWAY_URL`), renders the
  `cloudflared` config and plist, then verifies `/healthz` and `/login` on both ports.
- `retire` moves the listed old routing plists aside and boots them out.
- Both are dry runs until `--apply`. `LocalDeployConfig.single_origin: true` makes the web build
  same-origin (`NEXT_PUBLIC_GATEWAY_PORT=""`), pooled apart from the default build.

## Old routing and the old tunnel (retire these)

- `~/.codex/staging` httpd routers: `ingress-a1eae6cf57` on macbook-air (public hostname to
  `:3000/:8000`), and `chat.local-3000` on every host. List their launchd labels in
  `retire_labels`; the `retire` phase boots them out and keeps their plists. Retire only after the
  public hostname works through the new ingress; their `httpd.conf` trees under `~/.codex/staging`
  are left on disk for rollback and can be deleted by hand later.
- The `meiva_cloudflared` plugin (started by `meiva_root`) must not run beside the managed sidecar:
  two connectors on one tunnel split traffic, one of them to the dead httpd route. Stop it before
  the switch and set `cloudflared_enabled=false` in the cluster config so a `meiva_root` restart
  cannot bring it back. The same `meiva_root` also still runs a `pty_sessions` daemon that duplicates
  `io.meiva.host.<node>.sidecar.pty-sessions` and a `meiva_tailscale` daemon; `retire_root` stops the
  whole root durably (see `docs/conventions/operations/retire-meiva-root.md`), and
  `tailscale_keeper` replaces the tailscale daemon. Stopping the root is what stops the old
  cloudflared, so `retire_root --accept-tunnel-gap` and this switch run back to back.
- `chat-loopback.*` and `zzyasus-tunnel` (macbook-air ssh port forwards) are node-to-node links.
  The `ui/app` route fallback only chooses which origin a client opens, so it does not cover them;
  whether anything still uses them is a question for their owners, and exit code 255 means the ssh
  link itself is down.

## Not covered by the proxy

WebSocket upgrades are not proxied (GET/HEAD/POST only). `ui/web` opens none in production: live
streams are SSE under `/api`, and the only `ws:` source is the CSP `connect-src` entry that mirrors
the gateway origin. A feature that adds a WebSocket must extend `web_proxy.py` first.

## Switch (per host)

1. Stop the old `meiva_root` cloudflared daemon (it would split traffic and the switch refuses to run
   while a `cloudflared` process exists outside the managed job). The public hostname is down from
   here until step 4.
2. Redeploy so the host has this release, then dry run:
   `python -m scripts.host_ops.host_deploy.single_origin --config fleet.json --targets <host>`.
3. `--apply`. Plists are backed up under `<host_home>/state/backups/single-origin-<id>/`; a failed
   check restores them and removes the managed `cloudflared` job.
4. Confirm the public hostname loads and logs in.
5. `--apply --phase retire` removes the old httpd routing jobs (plists are kept in
   `.../single-origin-<id>/retired/`).

## Rollback

- Failed `switch`: automatic (plists, config and the `cloudflared` job restored; host and web
  restarted). The old `meiva_root` cloudflared stays stopped: start it again by hand.
- After a successful `switch`: copy the plists back from the backup directory, `launchctl bootout`
  the `io.meiva.host.<node>.sidecar.cloudflared` label, reload web, restart host.
- After `retire`: copy the plist from `retired/` back to `~/Library/LaunchAgents` and
  `launchctl bootstrap gui/<uid> <plist>`.

## Not tested

Nothing here has run on a real host or against Cloudflare: the scripts are exercised with fake
`launchctl`, `curl` and `pgrep`. Public downtime between steps 1 and 4, `meiva_root` pty-sessions and
tailscale daemons, and whether `launchctl kill SIGTERM` drains the real host within 60 s are
unverified here.
