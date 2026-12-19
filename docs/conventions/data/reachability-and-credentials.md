# Reachability & credentials contract

Cross-machine dialing in the cluster has exactly two facts to get right:
**where** each host can be reached, and **what credential** authenticates the
call. This document is the single written contract for both. Code that
advertises an endpoint, dials a peer, or verifies a credential references this
file.

The cluster is a trusted personal group of four Macs on one Tailscale tailnet:
`macbook-air`, `macmini`, `company-air` and `company-mini`. There is no public
ingress and no gateway or shared database: each host runs its own agent host
(SQLite `state/host.db` plus one `state/agents/<uuid>/agent.db` per agent) and
peers talk to each other directly.

## Endpoint advertisement

Every host serves one inbound base URL, its `/api` on port 8280, and peers dial it
at the host's tailnet address. Prefer the tailnet DNS name (MagicDNS) over a raw
`100.x` address: IPv6-only carrier networks NAT64-synthesize IPv4 literals and the
request never enters the tunnel.

| Host role | Advertised url | Dialers |
|---|---|---|
| any of the four Macs | `http://<host-tailnet-name>:8280` | peer hosts (delivery, handoff, directory reconcile), the operator's CLI and web UI |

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
| Peer-to-peer requests (delivery, directory and operator reconcile) | the shared cluster bearer token file `peer.cluster_token_file` (`cluster-token`), sent as `Authorization: Bearer` with `X-Meiva-Peer-Host` naming the sender | the receiving host, constant-time comparison of the token digest; the sender must be another known host (`{node} ∪ peer.endpoints` from its `host.json`) |
| A host's local `/api` for the operator's CLI, SDK and web UI | a bearer token from the host's private operator token file (mode `0600`, at least 32 random bytes) | the host's API auth, constant-time comparison; a blank token never verifies |
| Local agent and service calls on one host | the agent host derives the caller from the local connection and its process ancestry; no database password or cluster secret is handed to the caller | the agent host (a cooperative boundary under one OS account) |
| Provider credentials (provider API keys and their extras, `MEIVA_EMBEDDINGGEMMA_API_KEY`, web-search keys) and the desktop auto-login's `MEIVA_CLUSTER_SECRET` | the single host credentials file named by `host.json` `credentials_file`, relative to the host home: mode `0600`, owned by the host user, `NAME=value` lines from the closed allowlist owned next to its reader (`base/host/credentials.py`) | the provider or consumer that declares that name, and the desktop app reading `MEIVA_CLUSTER_SECRET`; the host refuses unknown names, bad modes or a foreign owner at boot and never logs a value |

Reach is a separate fact from credentials. Remove a host from every peer's
`host.json` endpoints when it leaves the cluster, and rotate the shared cluster
token file to retire every peer credential at once. There is no operator key or
signed membership to revoke.

Secrets never ride argv or logs. A host holds the shared cluster token file,
the local operator token file and the credentials file named by `host.json`.
The host reads the credentials file once at boot. **Delivery rule:** the host
hands each child process only the credential names it needs, in the child's
launch spec:

- an allowlisted environment for processes the host spawns (harness CLIs and
  MH exec/SDK children): `BRAVE_API_KEY`, `JINA_API_KEY` and
  `DEEPSEEK_API_KEY`, alongside the launch facts those processes need. External
  CLIs use their own default login and config home;
- Native `ProviderKeys` and semantic-memory locators, built from the same file;
- `--credentials-file <abs path>` argv and `--require-api-key` for launchd
  sidecars that read the file themselves: the `embeddinggemma` and
  `memory-indexer` sidecars. `host_deploy` renders both flags from `host.json`
  `credentials_file`; a missing `credentials_file` refuses their unit specs.

The desktop app reads `MEIVA_CLUSTER_SECRET` itself from the same file for local
auto-login. The host never hands that name to a child process.

The credentials file accepts UTF-8 without a byte-order mark (BOM), one
`NAME=value` line per file line, blank lines and lines whose first
non-whitespace character is `#` ignored, surrounding whitespace stripped, CRLF
accepted, and names from the closed allowlist. A value is written raw: it is
non-empty, has no NUL or carriage return, is not wrapped in matching single or
double quotes, and contains no ` #`. Quotes, inline comments, `export`,
interpolation and legacy dotenv forms are refused; errors report `path:line`
and the kind of error only, never a value or any part of the malformed line.

The shipped desktop app (`ui/app`) reads `MEIVA_CLUSTER_SECRET` from the host
credentials file named by `host.json` `credentials_file` for auto-login. It
resolves the path relative to the host home and applies the same strict syntax;
a missing, unreadable or malformed named file is refused loudly and the value
is never logged.

No process reads `$MEIVA_HOME/.env` any more: the retired `base/config` boot,
`base/cluster/derive.py:redis_password_from_env`, the CLI database runtime and
the embeddinggemma/memory-indexer `.env` fallbacks are gone, and the desktop
auto-login moved to the credentials file. The one final migration moves
`MEIVA_CLUSTER_SECRET` into each host's credentials file and deletes the stale
copies.

## Verification

- Peer dialers present the shared cluster token as `Authorization: Bearer
  <token>`; receivers compare the token digest in constant time and fail closed
  on a blank configured token, rejecting a sender that is not another known host.
- Local operator callers present `Authorization: Bearer <token>`; the receiver
  compares in constant time and fails closed on a blank configured token.
- After a firewall, Tailscale or address change, check that each of the four hosts
  can reach each other host's `:8280` over the tailnet, not only over loopback.

## New host checklist

| Key / file | Default | What the open value allows | Check |
|---|---|---|---|
| operator token file | created at host setup | any local process able to read the file acts as the operator | file mode is `0600`; it is the conventional `LOCAL_TOKEN_FILE_NAME` (`base/host/host_bootstrap.py`) in `~/.meiva/host/` unless `~/.meiva/host/host.json` names another `local_token_file` |
| launchd plists and deploy staging | written by the deployer | a plist keeps its job's `EnvironmentVariables`, so any credential mistakenly placed there can be read by local processes; `host preflight` strips the retired Claude subscription-token entry from an installed copy | the deployer writes every plist it stages or installs, and every other staged file, as mode `0600` (a new file renamed over the old one) in `0700` directories (`scripts/host_ops/host_deploy/owner_only.py`); copies an earlier deployer left under `~/.meiva/host/state/deploy-staging/` and `state/backups/` keep their old mode until removed |
| Tailscale ACL | the tailnet default admits every device | any tailnet device can reach `:8280` | restrict `:8280` to the four hosts, then verify each pair |
| host credentials file (`host.json` `credentials_file`) | none (no credentials) | any local process that can read the file holds every credential line in it | path relative to the host home; mode `0600`, owned by the host user; raw `NAME=value` lines from the allowlist (see the accepted syntax above); host boot refuses a missing named file, a symlink, a BOM, quotes or inline comments, a bad owner or mode, an unknown name or a duplicate. Legacy `.env` provider lines move here |
