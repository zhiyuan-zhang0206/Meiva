# Gateway Entry Points

## Entry points

- `gateway/app.py` — FastAPI application factories (`create_app`, `create_app_from_environment`), cold `openapi_schema()`, lifespan, middleware, route mounting
- `gateway/http/config.py` — frozen `GatewayConfig` (`gateway_config_from_boot`, the one place the root reads settings for handlers; the root also hands it the account home, the memory directory under it and the `rng` every request id, attempt id, upload batch id and session key is drawn from) shared across app assembly, auth, CORS, memory reads, and lifespan; its groups (`display`, `models`, `sse`, `alerts`, `pages`, `memory_search`, ...) carry the tunables a route reads, and `gateway_config(request)` hands it to a handler; the same module declares `GatewayAppState`, the typed shape of `app.state`, and `gateway_state(request)` (or the `GatewayStateDep` dependency) is how a handler reads it ([Gateway App State](app-state.md))
- `gateway/__main__.py` — `.venv/bin/python -m gateway` → uvicorn
- `gateway/cluster/server.py` — the process root `main(home=..., config=..., build_app=...)`: it reads three facts from the booted config and executes the plan `gateway/cluster/serve_plan.py` returns
- `services/wake/schedule_manager/engine.py` — the schedule execution engine; the ScheduleManager launches `services/wake/schedule_manager/runner.py` to compose the SDK in an independent process
- `scripts/entrypoints/gateway.py` — canonical launch script (per `gateway/app.py` docstring)

`gateway.app.main` boots the `ConfigBoot`, resolves the Meiva home once and hands both to `server.main`;
the borrowed builder then derives the memory directory from the home the process was given. `serve_plan` is a
strict module over three values (does this machine serve the gateway role, does it declare a
reachable address, is hot reload on) and returns what `main` then does in order: require the
cluster secret, bind the loopback or every interface, require the transport-encryption
declaration off the loopback, raise the cluster's minimum code version, and either build the
app or leave it to a reload worker's factory. The effects (schema assertion, pidfile, fd limit,
logging, `faulthandler`, uvicorn) are the shell's; they are process globals, so the tests run the
real `main` in a child process against the throwaway Postgres
(`gateway/tests/bootstrap/test_server.py`) and assert the pidfile, the served port, the
`deployment_state.min_code_version` row and the exit on SIGTERM.

`cluster/process_boot.py` owns one immutable first-module-load image shared by
the Python entry and the ASGI factory entry (`gateway.app:create_app_from_environment`).
Each root creates its own `GatewayProcess` (`http/process.py`): its `CodeVersion` and `ProcessDbGate`
are shared by logging and all database handles, never stored as module state.
The Python entry lends its root to `create_app(..., process_ownership="borrowed")`;
the ASGI factory entry passes `process_ownership="owned"` so the lifespan closes its root.
Health, local cluster status and MCP status report that same image, including
unknown SHA, without reading a later checkout HEAD. Uvicorn reload children
capture their own generation in their new process. Startup failures still
close constructed clients; cleanup errors preserve the original primary.
The lifespan registers each start-up resource for release as it acquires it, with
`gateway.app.startup_releases`, and unwinds them in reverse order: telemetry flushers, the
MCP manager, upload recovery, the runtime monitor, HTTP clients and the inspector cache finish
before the pools close, and one failing release never skips the rest. A start-up error is the
error that propagates; a release that also fails is a note on it. The lifespan calls the real
client builders, the cron registration and the flushers directly; the flushers and the
notification outbox run as named tasks (`gateway-latency-flusher`, `gateway-auth-flusher`,
`gateway-notification-outbox`) that the lifespan tests find in `asyncio.all_tasks()`. The
release policy is asserted with plain steps in `gateway/tests/bootstrap/lifespan/test_startup_releases.py`;
the ordering against the real pools and tasks in `test_gateway_lifespan.py` and
`test_inspect_lifespan.py`.

Routes call the real configuration RPCs, command catalog, receipt writers and wake publishers
directly; transactional helpers require the collaborators as arguments and retain transaction
ownership. A test controls them with real resources (a runner served on a listener, the
throwaway Postgres and Redis), never through a handle on the application.

Bootstrap credential validation reads the app's captured `GatewayConfig`, just like
request authentication. Page URL construction reads its serving process config;
neither path falls back to the ambient process settings.

The snapshot's required `memory_root` supplies search, graph, note, pool and refresh
routes. The composition boundary resolves the existing `base.paths.gateway_memory_dir`
from the current process home and the startup config's machine roles: a combined
gateway/runner uses `$MEIVA_HOME/gateway/vault/memory`, while a gateway-only unit uses
`$MEIVA_HOME/vault/memory`. `ConfigBoot` owns the role values, not the process home.
These routes keep the captured path instead of resolving the ambient home
again per request. Explicit app builders can supply different roots without
patching the path resolver; each app also owns its graph cache. Cold OpenAPI
assembly supplies a non-existent path without resolving the runtime home.

Refresh passes that notes root to `memory_repo.pull_main`, which performs Git
operations at the parent Vault checkout, with keep-local and
track-branch read from the existing process ConfigBoot for each request. The
indexer and memory checkout initialization retain their existing composition.
See [memory route contracts](../routers/docs/memory.md).

## One data root per process

`GatewayProcess` takes `home`: the data root its entry read once from `$MEIVA_HOME`.
Every owner the process builds reads that value — the event writer and the bus
(`event_bus_config_from_config`), the config authority's `<home>/.env`,
the skills load dir, a deleted schedule's work dir, the health identity, the
generation ledger and session key behind `cluster_credential` / `session_mints`. Request paths read
`gateway_state(request).gateway_process.home`; none resolves the process default again, so a second
app in one process reads none of the first root's files. `GatewayProcess.home` keeps the
entry's unresolved string, so `/api/health` still reports the exact `$MEIVA_HOME` that
`probe_unit_home` compares against; owners that take a filesystem path resolve it
themselves.

## Frozen Chat

The standalone `gateway.http.node` entry can serve a frozen Chat roster and
publication history from a separate operator-approved bundle. To opt in, supply
`--frozen-chat-directory`, `--frozen-chat-operator-key`, `--frozen-chat-cluster`,
`--frozen-chat-archive-sha256`, and `--frozen-chat-manifest-sha256`. The last
option pins the reviewed canonical payload bytes. The directory and its Agent subdirectories
use mode `0700`. Evidence files are owner-owned regular files with mode `0600`
and a single hard link.

`manifest.json` holds `payload` and `signature`. The payload uses the peer
contract's canonical JSON serialization and has domain
`meiva.frozen-chat-read-model.v1`. It pins the cluster, archive SHA-256,
snapshot time, approved display rows and every page's exact byte digest and
entry count. The signature is the Ed25519 signature over those payload bytes.
Pages are named `<agent-uuid>/page-00000.json` in consecutive order as declared
by the manifest. Each page carries domain `meiva.frozen-chat-page.v1`, the
archive SHA-256, the Agent UUID, and at most 128 entries and 8 MiB.

`GET /api/node/chat/agents` returns the approved historical display rows and
snapshot time. `GET /api/node/chat/agents/{alias}/timeline` verifies a page before
returning it with `Cache-Control: no-store`. Its optional decimal `after_id`
cursor uses the frozen display sequence. The default `order=asc` starts at the
oldest page. Use `order=desc` with `after_id=0` for the newest page, then follow
the returned cursor in the same order to read older pages. Each entry keeps its original decimal
identifier separately. Missing content and attachments carry explicit markers,
and publications retain their original seen status. Both routes use the Node
Gateway bearer check. The bundle grants read access to those two routes without
affecting the live Owner roster, placements, inbox, SDK or schedules.

The directory returns `manifest_sha256`. Include it on every timeline
request, including the first page and requests in either order. The Gateway
returns 409 with a reload message when the request uses a missing or different
digest. Display sequence cursors and saved reading positions belong to the
manifest that issued them. A coordinated snapshot update uses the same new
manifest pin for all shard readers and ingress nodes.

Reload an old browser tab to obtain the current directory and bookmark pin.
During a rollback, restore the corresponding Gateway, browser and signed
bundle together so that a tab holding a different digest receives 409.

### Original-owner Chat relay

For a distributed frozen bundle, install the same pinned signed manifest on
each Node and keep each page only on its signed original owner. Configure
`--frozen-chat-relay-profile` on the browser Gateway. The private JSON profile
names the local enrolled Node, pins the approved `genesis_digest` and
`membership_sha256`, carries the signed `membership` chain, and maps the
other signed owners to `endpoints`. Supply the enrolled secret as
`node_key_file` under the explicit Node home. When the established Node key
lives in a separate protected home, set `node_key_home` to that absolute
owner-only directory and keep the key in place. All Nodes verify the key and
the chain with the approved operator key. The optional `peer_tls_ca_file`
is a private local file with the CA for HTTPS peer verification.

Run a separate `python -m gateway.http.frozen_chat_peer` listener with the same
Node home, frozen evidence and relay profile options. Supply `--host`,
`--port`, `--tls-cert-file`, and `--tls-key-file` on the protected network.
Configure literal peer IP origins. The listener verifies the signed sender
against the connection source IP.
An existing secured tunnel can terminate the peer HTTP hop on loopback.
The dedicated listener serves one signed page request route. Deploy it
with a network allowlist for the enrolled peer endpoints.

Each browser Gateway serves the complete signed directory locally. For a
timeline it either reads its own page or sends one Node-signed request to
the owner named in the manifest. The reply is signed over the request
digest and page digest. The Gateway then verifies the page against its own
pinned manifest. A peer timeout or invalid reply returns 503 for that
remote owner's page, while the directory and other owners remain available.
Browser and Owner bearer credentials stay on their original hops.

### Frozen Chat context

The same authenticated directory can expose three original-owner resources.
Use `GET /api/node/chat/agents/{alias}/context/{kind}?manifest_sha256=<digest>`
with `to-user`, `ongoing`, or `inspector` for `kind`. The only accepted query
is the active directory digest. Unknown aliases return 404 and missing or stale
pins return 409. Missing evidence, unavailable owners, or failed integrity
checks return 503. A verified absent or blank document returns 200 with
`state: empty`. A verified blank file retains its modification time and SHA-256.
Present documents return `state: ready` with the UTF-8 Markdown, modification
time and SHA-256. Inspector responses carry the signed identity and harness
with any independently approved historic attributes. An omitted attribute
represents missing evidence for that attribute. The optional Inspector
`activity` holds the original usage statistics for all time, five minutes,
one hour, one day and seven days in that order. Each window uses the original
Agent alias and the ledger totals for the corresponding interval ending just
before the signed Chat snapshot. The activity `as_of` is that snapshot time.
These resources are read-only and carry `Cache-Control: no-store`.

Configure `--frozen-chat-context-directory` and
`--frozen-chat-context-manifest-sha256` together on the browser Gateway and the
dedicated context listener. The context directory uses the existing owner-only
file and directory modes. Its `manifest.json` contains an Ed25519 signature
over canonical JSON with domain `meiva.frozen-chat-context.v1`, the cluster,
archive and Chat manifest digests, the authorization validity window, and the
signed Agent UUID, original alias, original owner, kind and local blob digest
for each resource. Keep the shared index on every reader and keep each local
blob only on its original owner at `<agent-uuid>/<kind>.json`. Markdown bodies
are bounded to 256 KiB. The Gateway reads these approved blobs from the sealed
directory and provides no workspace file or link lookup.

Run a distinct `gateway.http.frozen_chat_peer` listener for context with the
same Node home, Chat and relay profile settings plus the two context flags,
`--frozen-chat-context-client-ca-file` and the listener TLS pair. Its only
route is the signed context peer exchange over mTLS. The relay profile maps
the other signed owners to literal HTTPS origins in `context_endpoints`.
It names the client certificate and key in `context_peer_client_cert_file`
and `context_peer_client_key_file`, and the server CA in `peer_tls_ca_file`.
Context requests bind the enrolled sender, original owner, operator principal,
current membership and all evidence digests to a one-request nonce and a short
expiration. The reply must be signed by the original owner and match the
requested resource digest. Keep the existing timeline listener on its
existing port with its existing options.

### Frozen Chat node status

`GET /api/node/status?manifest_sha256=<digest>` uses the Node browser bearer and
the active, signed Chat directory digest. It reports each original owner in
that directory. The entry Gateway reports its own response. The Gateway
queries configured owner peers concurrently with a two-second probe budget
over the existing context mTLS listener. A peer signs a fresh challenge that
binds both nodes, the membership revision, archive and manifest digests, the
operator scope and a short expiration. It returns no operational payload. A
failed peer verification affects only that row, and an unconfigured probe
reports `unverified`.

Set `--status-owner-home` to the expected local Agent Owner unit home to add a
read of its configured loopback `/healthz`. The Gateway checks the daemon name
and home and exposes only its observed `responding`, `degraded` or `unavailable`
state. Gateway and peer responses attest their read endpoints. Agent counts,
uptime, pause state, service inventory, and full-cluster health have no verdict
in this endpoint. The response is `Cache-Control: no-store`.

Parent node: [Gateway](gateway.md).

The route-contract test recursively follows the current FastAPI include
wrappers' `effective_candidates` to leaf routes and reads methods from
`original_route`. Inspecting only the wrapper can omit routes from the contract
inventory; this describes the integrated route representation, not a promise
about every future framework version.

## Owner-local Node gateway

The Node gateway serves one running owner-local agent host over loopback HTTP.
Its roster contains locally owned UUIDv7 agents and also lists configured local read-only imports when present. The gateway passes message
admission and conversation reads to that host and opens no PostgreSQL pool,
Redis client, or agent SQLite connection.

Start the Node gateway with separate mode-0600 bearer files for the gateway
and the agent host. Paths are absolute or relative to the explicit Node home.

```bash
.venv/bin/python -m gateway.http.node --home /absolute/node-home \
  --owner-url http://127.0.0.1:18081 --port 18080 \
  --token-file gateway-token --owner-token-file owner-token
```

The default listener is loopback. Serve the frontend's `/node` page and its
`/api/node/` requests on the same origin, forwarding the latter to this listener.
A non-loopback listener requires both `--tls-cert-file` and `--tls-key-file`.
Use the gateway credential in the browser and reserve the owner credential
for the gateway-to-host hop.

| Method and path | Behavior |
| --- | --- |
| `GET /api/node/agents` | List this host's local agent UUIDs, harnesses, and owner generations. |
| `GET /api/node/agents/{agent}/timeline` | Read input, status, and available provider reply evidence in inbox order. Supply `after_id` and `limit` to continue at `next_after_id`. |
| `POST /api/node/agents/{agent}/turns/{inbox_id}/cancel` | Stop one claimed turn using its decimal inbox ID and placement `generation`. Retries target the same claim. |
| `POST /api/node/agents/{agent}/inbox` | Submit `operation_key` and `content`. Reuse the same operation key and content to retrieve the receipt without adding another inbox row. |

Each route requires `Authorization: Bearer <gateway-token>`. The gateway
returns 503 when the local host is unavailable. The owner remains responsible
for persistent deduplication, resume, provider evidence, and the publication
projection. The existing `python -m gateway` entry continues to serve the
legacy API.

### Frozen cluster usage

`GET /api/node/status/usage` uses the Node operator bearer and serves an
approved historical cluster snapshot. Enable it with
`--frozen-status-usage-directory` and `--frozen-status-usage-manifest-sha256`.
The reader uses the same operator key, cluster and cut as the Gateway's
approved Frozen Chat. The private directory holds
`manifest.json`, an Ed25519 envelope over canonical JSON with domain
`meiva.frozen-status-usage.v1`. The payload binds the current cluster, frozen
archive, original ledger label, cutoff, expiry and complete historical usage
windows. The Gateway checks the authorization period on every read.

The default window is 24 hours. The supported values are `0` (five minutes),
`1`, `6`, `24`, `72`, `168` and `720`. Each response identifies its cutoff
and usage manifest pin, and is served with `Cache-Control: no-store`. A
subsequent request can provide `manifest_sha256` to require the same approved
snapshot. The payload contains ledger costs and tokens. Vendor amounts may be
unavailable, and live alerts, plugin statistics, attention and service status
have independent sources.

### Live controls on a signed numeric Chat

The existing Node bearer authenticates `GET /api/node/chat/live/agents`.
An entry requires a signed operator grant and an active current Owner
transaction. The Owner sends its verified legacy alias, canonical UUID, Node
and generation, as well as its specific submit and stop capabilities. An
unavailable or unconfigured Owner contributes no writable entry.

The original Chat joins the signed archived alias and UUID to that live entry.
The archived timeline and context retain their original signed snapshot pin.
For current display names, the Gateway can take `--live-chat-labels-file`
under its existing home. This optional, owner-owned mode-0600 JSON file has
an `agents` list of objects containing an Agent UUID in `agent`, its approved
decimal string in `alias`, and its current display name in `label`. A label
appears only in the authenticated live roster on an exact UUID and alias
match. A label cannot expose a new Agent or change its current permissions.
All live roster, send, read and stop operations require their existing grants.

Live actions use the ordinary `/api/node/agents/{uuid}` routes with the expected
current generation query on timeline, inbox and cancel. The Owner uses its ordinary
transaction, current signed placement, and operator grant on each action. The
descending live timeline carries its own `before_id` cursor. The archived
manifest is not a live authorization source, and the live router has no
fallback to the general local inbox when a grant is missing.
