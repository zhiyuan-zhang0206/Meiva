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

Every host serves one inbound base URL, its `/api` on port 8280, and peers dial it
at the host's tailnet address. Prefer the tailnet DNS name (MagicDNS) over a raw
`100.x` address: IPv6-only carrier networks NAT64-synthesize IPv4 literals and the
request never enters the tunnel.

| Host role | Advertised url | Dialers |
|---|---|---|
| any host | `http://<host-tailnet-name>:8280` | peer hosts (delivery, handoff, directory reconcile), the user's CLI and web UI |

Two rules:

1. **A host advertises its tailnet name, never loopback.** Loopback is legal only
   when nothing remote dials it (a single box or a scratch home). A host that
   advertises `localhost` to a peer makes that peer dial itself and report the
   wrong machine online.
2. **Reachability is not trust.** Every authenticated route still requires a
   credential below. A listener answering on loopback is not proof it is
   reachable from another host; on macOS, `meiva firewall status` audits the
   Application Firewall against the allowlist manifest and `meiva firewall sync`
   applies it.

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
launch facts, including the single-origin gateway port setting.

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
  can reach each other host's `:8280` over the tailnet, not only over loopback.

## New host checklist

| Key / file | Default | What the open value allows | Check |
|---|---|---|---|
| unified token file (`meiva.token`) | created at host setup | any local process able to read the file acts as the user and cluster peer | file mode is `0600`; always `MEIVA_TOKEN_FILE_NAME` (`meiva_meta_harness/host/host_bootstrap.py`) in `~/.meiva/host/`; identical on every host in the Fleet |
| launchd plists and deploy staging | written by the deployer | a plist keeps its job's `EnvironmentVariables`, so any credential mistakenly placed there can be read by local processes; the process owner never copies credential names into a child, and the final migration removes credential-named plist lines | the deployer writes every plist it stages or installs as mode `0600` (a new file renamed over the old one); copies an earlier deployer left under `~/.meiva/host/state/deploy-staging/` and `state/backups/` keep their old mode until removed |
| Tailscale ACL | the tailnet default admits every device | any tailnet device can reach `:8280` | restrict `:8280` to the cluster's hosts, then verify each pair |
| host credentials file (`host.json` `credentials_file`) | none (no credentials) | any local process that can read the file holds every credential line in it | path relative to the host home; mode `0600`, owned by the host user; raw `NAME=value` lines from the allowlist (see the accepted syntax above); host boot refuses a missing named file, a symlink, a BOM, quotes or inline comments, a bad owner or mode, an unknown name or a duplicate. |
