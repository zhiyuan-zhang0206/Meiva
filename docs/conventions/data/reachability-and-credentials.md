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
| Peer-to-peer requests (delivery, handoff, directory and placement reconcile) | an Ed25519 signature by the sending host's enrolled key, over a request that carries the cluster id; membership and placement are signed by the operator key | the receiving host, against its last verified signed membership log (`base/cluster/docs/peer-contract.md`) |
| A host's local `/api` for the operator's CLI, SDK and web UI | a bearer token from the host's private operator token file (mode `0600`, at least 32 random bytes) | the host's API auth, constant-time comparison; a blank token never verifies |
| Local agent and service calls on one host | the agent host derives the caller from the local connection and its process ancestry; no database password or cluster secret is handed to the caller | the agent host (a cooperative boundary under one OS account) |
| Provider keys (`ANTHROPIC_API_KEY` and others) | per-machine `~/.meiva/.env` | the provider |

Reach is a separate fact from credentials. A revoked host stops receiving new
operations when its revocation arrives, and handoffs it already completed stay in
the placement chain. A host whose device identity does not match its enrolment
starts fenced until the operator re-enrols it.

Secrets never ride argv or logs. Keep the operator private key outside every
runner; hosts hold only their own host key and the operator token file.

## Verification

- Peer dialers sign each request with the host key; receivers verify against the
  last verified membership and reject an unknown, revoked or stale-generation
  sender.
- Bearer callers present `Authorization: Bearer <token>`; the receiver compares
  in constant time and fails closed on a blank configured token.
- After a firewall, Tailscale or address change, check that each of the four hosts
  can reach each other host's `:8280` over the tailnet, not only over loopback.

## New host checklist

| Key / file | Default | What the open value allows | Check |
|---|---|---|---|
| operator token file | created at host setup | any local process able to read the file acts as the operator | file mode is `0600`; it is the conventional `LOCAL_TOKEN_FILE_NAME` (`base/host/host_bootstrap.py`) in `~/.meiva/host/` unless `~/.meiva/host/host.json` (a legacy `node.json` is still read) names another `local_token_file` |
| launchd plists and deploy staging | written by the deployer | a plist keeps its job's `EnvironmentVariables`, which can hold a credential (a host plist may carry `CLAUDE_CODE_OAUTH_TOKEN`); any local process able to read a copy holds it | the deployer writes every plist it stages, backs up or installs, and every other staged file, as mode `0600` (a new file renamed over the old one) in `0700` directories (`scripts/host_ops/host_deploy/owner_only.py`); copies an earlier deployer left under `~/.meiva/host/state/deploy-staging/` and `state/backups/` keep their old mode until removed |
| launchd unit file modes | every unit plist the deployer renders (host, web, sidecars, cloudflared, the Tailscale keeper, the deploy updater) and every external bridge plist | a unit with launchd's default mask `022` creates its databases, logs and sockets readable by every local account | the plist carries `Umask` 63 (octal `077`, `base.native_process.umask.UNIT_UMASK`), so a unit's files are owner-only; the host and the pty-sessions service start agent and terminal work with mask `022` (`AGENT_CHILD_UMASK`), so what that work creates keeps the modes a login shell gives; a unit installed before this key keeps its old mask until the cutover reinstalls and reloads it |
| Tailscale ACL | the tailnet default admits every device | any tailnet device can reach `:8280` | restrict `:8280` to the four hosts, then verify each pair |
| `~/.meiva/.env` provider keys | unset | provider calls fail | present on each host that runs agents; set once per machine |
