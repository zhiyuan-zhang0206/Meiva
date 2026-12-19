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
| Provider keys (`ANTHROPIC_API_KEY` and others) | per-machine `~/.meiva/.env` | the provider |

Reach is a separate fact from credentials. Remove a host from every peer's
`host.json` endpoints when it leaves the cluster, and rotate the shared cluster
token file to retire every peer credential at once. There is no operator key or
signed membership to revoke.

Secrets never ride argv or logs. A host holds only the shared cluster token file
and the local operator token file.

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
| launchd plists and deploy staging | written by the deployer | a plist keeps its job's `EnvironmentVariables`, which can hold a credential (a host plist may carry `CLAUDE_CODE_OAUTH_TOKEN`); any local process able to read a copy holds it | the deployer writes every plist it stages or installs, and every other staged file, as mode `0600` (a new file renamed over the old one) in `0700` directories (`scripts/host_ops/host_deploy/owner_only.py`); copies an earlier deployer left under `~/.meiva/host/state/deploy-staging/` and `state/backups/` keep their old mode until removed |
| Tailscale ACL | the tailnet default admits every device | any tailnet device can reach `:8280` | restrict `:8280` to the four hosts, then verify each pair |
| `~/.meiva/.env` provider keys | unset | provider calls fail | present on each host that runs agents; set once per machine |
