# Reachability & credentials contract

Cross-machine dialing in the cluster has exactly two facts to get right:
**where** each host can be reached, and **what credential** authenticates the
call. This document is the single written contract for both. Code that
advertises an endpoint, dials a peer, or verifies a credential references this
file.

The cluster is a trusted personal group of hosts on one private network (a
Tailscale tailnet). There is no public ingress and no gateway or shared database: each host runs its own agent host
(SQLite `state/host.db` plus one `state/agents/<uuid>/agent.db` per agent) and
peers talk to each other directly.

## Endpoint advertisement

Peers dial a Host's peer listener, not its API port. `peer.host` and `peer.port` in
`host.json` say where the listener binds, and `peer.endpoints` holds the base URL of
every other Host (port 18282 in the examples here). The listener binds the Host's
tailnet address inside `peer.protected_peer_network`. Prefer the tailnet DNS name (MagicDNS) over a raw
`100.x` address: IPv6-only carrier networks NAT64-synthesize IPv4 literals and the
request never enters the tunnel.

| Host role | Advertised url | Dialers |
|---|---|---|
| any host | `http://<host-tailnet-name>:18282` | peer hosts (delivery, handoff, directory reconcile) |

Two rules:

1. **A host advertises its tailnet name, never loopback.** Loopback is legal only
   when nothing remote dials it (a single box or a scratch home). A host that
   advertises `localhost` to a peer makes that peer dial itself and report the
   wrong machine online.
2. **Reachability is not trust.** Every authenticated route still requires a
   credential below. A listener answering on loopback is not proof it is
   reachable from another host.

## Credentials

| Surface | Credential | Verifier |
|---|---|---|
| Peer-to-peer requests (deploy, delivery, directory, sync, schedules, status, balances and user routes) | the shared Fleet bearer token file `meiva.token`, sent as `Authorization: Bearer` | the receiving host compares the token digest in constant time and checks declared senders against the other hosts in its `host.json` |
| A host's local `/api` for the user's CLI, SDK and web UI | the exact same `meiva.token` file (mode `0600`, 32–256 URL-safe chars) | the host's API auth, constant-time comparison; a blank token never verifies |
| Local updater `POST /host-local/quiesce` over loopback | `<host_home>/meiva.token` | the local host listener compares the token digest in constant time |
| Local agent and service calls on one host | the agent host derives the caller from the local connection and its process ancestry; no database password or cluster secret is handed to the caller | the agent host (a cooperative boundary under one OS account) |
| Provider credentials (provider API keys and their extras, web-search keys) | the single host credentials file named by `host.json` `credentials_file`, relative to the host home: mode `0600`, owned by the host user, `NAME=value` lines from the closed allowlist owned next to its reader (`meiva/support/credentials.py`) | the provider or consumer that declares that name; the host refuses unknown names, bad modes or a foreign owner at boot and never logs a value |

Reach is a separate fact from credentials. Remove a host from every peer's
`host.json` endpoints when it leaves the cluster, and rotate `meiva.token`
across every host to retire every operator, browser, CLI, and peer credential
at once. There is no user key or signed membership to revoke.

The browser port is the exception for a browser on the host itself, described
next.

## A browser on this computer needs no login

The Host has one listener, `deploy.browser_port` (8280), loopback only unless it
serves TLS. It gives no web page: pages come from the web server (port 8290),
which forwards `/api` to the Host and names the address the browser used in
`X-Forwarded-Host`.

**The door.** Who a request is from is decided once, by `admit`
(`meiva_meta_harness/host/net/browser_origins.py`):

| Kind | How it is recognized | Login | What it opens |
|---|---|---|---|
| This computer | a loopback peer asking a loopback address, as below | none | every route |
| Web page | the name is a configured HTTPS origin (`deploy.host.browser_origins`) | always | `/api/*` |
| Cloud MCP | the name is the external MCP issuer's (`external_mcp_issuer_url`) | OAuth or the token | `/mcp` and OAuth |
| Anyone else | | refused with 403 | nothing |

The name is the `Host` of the request. When the peer is on this computer and
`Host` is one of this computer's addresses, `X-Forwarded-Host` replaces it if
present: that is how the web server's rewrite arrives. A client of a public name
cannot claim another name with that header.

A route is open to this computer only unless the line that mounts it says
otherwise (`Doors.mount`, `meiva_meta_harness/browser_http/doors.py`); any other
kind gets 404 for it. So `/mcp/local`, the Bridge, `/bridge/admin/revoke`,
`/healthz` and whatever is added without a declaration are closed to every
public name, and a tunnel or reverse proxy needs no list of paths.

**This computer** takes all of these:

- the peer is a loopback address, and the connection is plain HTTP;
- there is exactly one `Host`, a loopback name with the port of a loopback origin:
  `localhost`, `127.0.0.1` or `[::1]` at the browser port and the web server
  port, or a configured loopback origin;
- every forwarding header agrees: `X-Forwarded-Host` names such an address,
  `X-Forwarded-Proto` is `http`, `X-Forwarded-Port` is such a port,
  `X-Forwarded-For` and `X-Real-IP` are one loopback address each. A header given
  twice, a list, an empty value, `Forwarded` or any other `X-Forwarded-*` header
  makes the request not local.

The peer address is needed and not enough: a tunnel, a proxy and the web server
all connect from loopback.

**This check alone is not a login.** A proxy that replaces `Host` with the
upstream address and adds no forwarding header (nginx's `proxy_pass` does so by
default), or a plain TCP forwarder, passes on requests that say nothing about
their origin, and a client can send `Host: localhost` itself through a
forwarder. A proxy or tunnel for the web page points at the web server and passes
`Host` unchanged; one for external MCP points at the Host and does the same.

The cross-site checks apply to every kind: an `/api` call carries
`X-Meiva-Browser-Origin`, which a page of another origin cannot set; it must be
an origin of that kind of request, and `Origin` and `Sec-Fetch-Site` must say
same origin. On this computer a file's bytes (`files/media`) are given without a
session cookie only to a request that shows it comes from a page of this computer
(`Sec-Fetch-Site: same-origin`, or a matching `Referer` when the browser sends no
`Sec-Fetch-Site`).

A listener that serves TLS treats nothing as local. The host-to-host listeners
serve no browser route and give nothing without the cluster token.

### Who can act without a login

The cost of no login: whoever can open a connection to the Host from this
computer can act as the user without knowing `meiva.token`.

| Who | What they get |
|---|---|
| The user's own programs and browsers | Everything the user can do in the web app. |
| Other operating-system users on this computer | The same. The mode of `meiva.token` no longer keeps them out. |
| Agents running on this computer | The same: an Agent can call the browser API as the user. |
| Containers on the host network | The same. |
| Containers on the default network | Nothing where the container cannot reach the host's loopback (Docker on Linux). The same where it can and sends a local `Host` (Docker Desktop through `host.docker.internal`). |
| SSH port forwarding to the port | The same as a local user, for anyone allowed to forward to this computer. |

The Bridge, `/mcp/local` and `/bridge/admin/revoke` still need their own token.

Secrets never ride argv or logs. A host holds the single unified `meiva.token`
and the credentials file named by `host.json`.
The host reads the credentials file once at boot. **Delivery rule:** credential
values never ride a child process environment. `base/host/env/processes.py` owns
one closed recipe per process kind; `meiva/support/credentials.py` owns the single
strict reader and allowlist:

- Meiva-owned processes (the host, Meiva Harness child, exec/SDK children and
  schedules) receive `MEIVA_NODE_HOME` (host home) and resolve the file named by
  `<host home>/host.json` `credentials_file` lazily at the first consumer that
  needs a provider or web key (`CredentialSource` in `meiva/support/credentials.py`);
  the same `HostCredentials` object feeds `ProviderKeys`, `meiva.web` and
  `meiva.understand`;
- External subscription CLIs (Claude Code, Codex, Antigravity) receive **zero**
  credential environment. Each CLI runs on its own default login and config home
  under the user's account `HOME`; the process owner's table lists each CLI's
  ambient-auth and config-dir variable names, and the session/probe environment
  closure removes them. Each child receives exactly that closed mapping, so
  `CLAUDE_CONFIG_DIR` is absent and Claude reads `<runner HOME>/.claude` with its
  default macOS Keychain entry (`Claude Code-credentials`), the same login a
  terminal `claude` uses; a set `CLAUDE_CONFIG_DIR`, even to the default path,
  would select a separate hashed Keychain entry. Probes use the same closed
  recipe as a real launch;
- Native `ProviderKeys` are built from the same file;
- `--credentials-file <abs path>` argv and `--require-api-key` for launchd
  sidecars that read the file themselves: the `memory-indexer` and
  `memory-search` sidecars. `host_deploy` renders `--credentials-file` from
  `host.json` `credentials_file` and renders `--require-api-key` only when
  `GEMINI_API_KEY` is present in that file; a missing `credentials_file`
  refuses the `memory-indexer` unit spec. Every unit's closed environment comes
  from `base/host/env/processes.py` with the host-level proxy keys in `deploy.env`.

Desktop and MCP launchers also use the table for Chrome, browser MCP
companions, SSH, ACP desktop wrappers, and MCP stdio servers. Deploy pool
builds supply the `DEPLOY_CHILD` recipe with the build's explicit uv and pnpm
launch facts, including the gateway port the web build forwards `/api` to.

The desktop app reads the host's unified `<host_home>/meiva.token` for native
auto-login and exchanges it at `POST /api/auth/login`; the credentials file is
not involved.

The credentials file accepts UTF-8 without a byte-order mark (BOM), one
`NAME=value` line per file line, blank lines and lines whose first
non-whitespace character is `#` ignored, surrounding whitespace stripped, CRLF
accepted, and names from the closed allowlist. A value is written raw: it is
non-empty, has no NUL or carriage return, is not wrapped in matching single or
double quotes, and contains no ` #`. Quotes, inline comments, `export`,
interpolation and legacy dotenv forms are refused; errors report `path:line`
and the kind of error only, never a value or any part of the malformed line.

The shipped desktop app (`ui/app`) reads `<host_home>/meiva.token` (absolute,
inside the host home, a regular non-symlink file owned by the user with no group
or other permission bits, at most 1 KiB holding a 32–256 character URL-safe
token) and presents it as a Bearer header to `POST /api/auth/login` with the
console origin in `X-Meiva-Browser-Origin` and `Origin`. A missing, unreadable
or malformed file is refused loudly and the value is never logged.

The [process table](../../../base/host/env/processes.py) builds child
environments from OS keys and validated launch facts. Provider and capability
keys are read through the [host credentials reader](../../../meiva/support/credentials.py).

## Verification

- Peer dialers present the unified `meiva.token` as `Authorization: Bearer
  <token>`; receivers compare the token digest in constant time and fail closed
  on a blank configured token, rejecting a sender that is not another known host.
- Because browser login, local host API, CLI, peer listeners, and shared
  `memory-search` all read the same `<host_home>/meiva.token`, any two hosts
  that authenticate as peers are guaranteed to share the same browser password.
- Local user callers present `Authorization: Bearer <token>`; the receiver
  compares in constant time and fails closed on a blank configured token.
- After a firewall, Tailscale or address change, check that each host
  can reach each other host's peer listener over the tailnet, not only over loopback.

## New host checklist

| Key / file | Default | What the open value allows | Check |
|---|---|---|---|
| unified token file (`meiva.token`) | created at host setup | any local process able to read the file acts as the user and cluster peer | file mode is `0600`; always `MEIVA_TOKEN_FILE_NAME` (`meiva_meta_harness/host/host_bootstrap.py`) in `~/.meiva/host/`; identical on every host in the Fleet |
| launchd plists and deploy staging | written by the deployer | a plist keeps its job's `EnvironmentVariables`, so any credential mistakenly placed there can be read by local processes; the process owner never copies credential names into a child, and the final migration removes credential-named plist lines | the deployer writes every plist it stages or installs as mode `0600` (a new file renamed over the old one); copies an earlier deployer left under `~/.meiva/host/state/deploy-staging/` and `state/backups/` keep their old mode until removed |
| Tailscale ACL | the tailnet default admits every device | any tailnet device can reach the peer listener (`peer.port`) | restrict it to the cluster's hosts, then verify each pair |
| host credentials file (`host.json` `credentials_file`) | none (no credentials) | any local process that can read the file holds every credential line in it | path relative to the host home; mode `0600`, owned by the host user; raw `NAME=value` lines from the allowlist (see the accepted syntax above); host boot refuses a missing named file, a symlink, a BOM, quotes or inline comments, a bad owner or mode, an unknown name or a duplicate. |
