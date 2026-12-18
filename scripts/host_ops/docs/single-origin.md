# Single-origin front door

One origin serves everything: the Agent Host browser port (`:8280`) answers `/api`, `/mcp`,
`/healthz`, `/oauth` and `/.well-known` itself and proxies every other path to the Next.js server,
which stays on loopback (`127.0.0.1:8290`). A managed `cloudflared` sidecar (`io.meiva.host.<node>.sidecar.cloudflared`, opt-in per host, not restarted by release diffs) is the only public ingress
and points every hostname at `:8280`, optionally through an ordered path allowlist. The client falls back across routes (loopback, Tailscale,
public HTTPS) in `ui/app`; it does not replace this ingress.

Opt in per host with a `single_origin` block in the fleet config (the host's `browser_port` and
`web_port`, 8280 and 8290 by default):

```json
"single_origin": {
  "cloudflared": {"bin": "...", "tunnel": "...", "credentials_file": "...", "hostnames": ["..."]},
  "retire_labels": ["<old httpd routing launchd label>"]
}
```

Optional `cloudflared.access_team` plus `cloudflared.access_aud` (both or neither) render
`originRequest.access` on each selected hostname's ingress rules. The connector checks the
Cloudflare Access JWT before forwarding those requests. By default, the settings apply to every
configured hostname. On a shared tunnel, set `cloudflared.access_hostnames` to a non-empty list
of the configured hostnames that require Access, for example `["app.example.test"]`. Copy the
team and audience from the old tunnel configuration when migrating a protected hostname.
`cloudflared.protocol` (`auto`, `http2`, `quic`) pins the transport.

Before routing a web hostname to a different host, check the target browser listener with
`GET /api/auth/check` and `X-Meiva-Browser-Origin: https://app.example.test`. A fresh request
should return HTTP 200 with `authenticated: false`; the listener needs that HTTPS origin in its
`--browser-origin` arguments. Each host issues its own browser session.

Optional `cloudflared.path_rules` restricts a hostname to a path allowlist:

```json
"path_rules": {
  "mcp.example.test": [{"path": "^/(\\.well-known/|oauth/|mcp($|/))", "port": 8280}],
  "quiet.example.test": []
}
```

Each hostname named there gets its rules in order (`hostname` + `path` regex to the rule's local
port), then a `http_status:404` for every other path; an empty list makes the hostname answer 404
for everything. A hostname not named there sends every path to the browser port. Every rule's
`path` is a Go RE2 regex that must start with `^` (cloudflared matches it anywhere in the path
otherwise), compile, and avoid lookaround, backreferences, quotes and control characters; rules for
a hostname outside `hostnames` and unknown rule keys fail the load. cloudflared matches the path
only: method and query restrictions are the host's half (the proxy forwards GET and HEAD only, and
`/api` routes answer 405 to methods they do not declare; see
`services/agent_runner/browser_http/tests/test_public_method_allowlist.py`). When replacing an httpd
allowlist, copy its path regexes here;
`services/agent_runner/host_deploy/tests/test_cloudflared_path_rules.py` holds the two
public allowlists in use today, checked against the retired configs.

What the code does, `scripts/host_ops/host_deploy/single_origin.py`:

- `switch` edits the installed host and web plists in place (`--browser-port`, `--web-upstream-port`,
  web `--port`/`--gateway-port`/`--host 127.0.0.1`, `MEIVA_NODE_GATEWAY_URL`), renders the
  `cloudflared` config and plist, then verifies `/healthz` and `/login` on both ports.
- `retire` moves the listed old routing plists aside and boots them out.
- Both are dry runs until `--apply`. `LocalDeployConfig.single_origin: true` makes the web build
  same-origin (`NEXT_PUBLIC_GATEWAY_PORT=""`), pooled apart from the default build.

## Old routing and the old tunnel (retire these)

- `~/.codex/staging` httpd routers: a public ingress router (public hostname to `:3000/:8000`)
  where a host had one, and `chat.local-3000`. List their launchd labels in `retire_labels`; the
  `retire` phase boots them out and keeps their plists. Retire only after the public hostname
  works through the new ingress. After cutover, `~/.codex/staging` and `~/.meiva/source` are
  archived on every host and removed later.
- The retired `meiva_cloudflared` plugin's keepalive must not run beside the managed sidecar: two
  connectors on one tunnel split traffic, one of them to the dead httpd route. `meiva_root` (which
  started it) is retired on every host; stop any leftover `cloudflared` process outside the managed
  job before the switch.
- `chat-loopback.*` and `zzyasus-tunnel` (macbook-air ssh port forwards) are node-to-node links.
  The `ui/app` route fallback only chooses which origin a client opens, so it does not cover them;
  whether anything still uses them is a question for their owners, and exit code 255 means the ssh
  link itself is down.

## Not covered by the proxy

WebSocket upgrades and write methods are not proxied (GET and HEAD only; `ui/web` has no server
actions or POST route handlers). `ui/web` opens no WebSocket in production: live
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
