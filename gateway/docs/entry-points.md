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

## Live Owner status

The standalone Node gateway answers operator-authenticated
`GET /api/node/status/live` from its loopback Owner. The Owner reports its own
reachability and checks enrolled peers through the existing signed Owner peer
channel, without reading agent state. An unconfigured peer is unverified, and
a failed or invalid reply is unavailable. This resource reports Owner
reachability; unrelated machine-service uptime is unavailable.

`GET /api/node/status/usage?hours=0|1|6|24|72|168|720` reports observed
activity on the local Owner. The value `0` selects five minutes. The Owner
records committed starts and settlements into a single time-indexed SQLite
projection. The endpoint does not read individual Agent databases. The
response reports the recording start and open executions from the current
Owner process. Pending inbox entries are outside this projection. The
response leaves provider tokens and costs unavailable until independently
verified settlement receipts are recorded.

`GET /api/node/status/balances` reads subscription quota snapshots independently
of the Usage window. The local Owner reads its configured, private collector
receipts and queries enrolled peers for their signed projections. Each account
appears once. Conflicting account claims are omitted and the affected nodes are
reported as unavailable. The gateway returns only subscription observation times,
remaining percentages, and reset times.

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

The default listener is loopback. Serve the frontend's Chat at `/` and
forward same-origin `/api/node/` requests to this listener.
A non-loopback listener requires both `--tls-cert-file` and `--tls-key-file`.
Use the gateway credential in the browser and reserve the owner credential
for the gateway-to-host hop.

| Method and path | Behavior |
| --- | --- |
| `GET /api/node/agents` | List this host's local agent UUIDs, harnesses, and owner generations. |
| `GET /api/node/agents/{agent}/timeline` | Read input, status, available provider replies, and optional work steps in inbox order. Supply `after_id` and `limit` to continue at `next_after_id`. |
| `POST /api/node/agents/{agent}/turns/{inbox_id}/cancel` | Stop one claimed turn using its decimal inbox ID and placement `generation`. Retries target the same claim. |
| `POST /api/node/agents/{agent}/inbox` | Submit `operation_key` and `content`. Reuse the same operation key and content to retrieve the receipt without adding another inbox row. |

Each route requires `Authorization: Bearer <gateway-token>`. The gateway
returns 503 when the local host is unavailable. The owner remains responsible
for persistent deduplication, resume, provider evidence, and the publication
projection. The existing `python -m gateway` entry continues to serve the
legacy API.

### Live Chat work steps

An operator Chat turn may include `work_steps` on the existing timeline entry.
Each step has a turn-local string `id`, a fixed display `name`, and the last
observed `status` (`running`, `completed`, or `failed`). A step without a proven
result retains its observed status. The timeline page size applies to turns,
and each turn carries all recorded steps. Step summaries contain only the
public name, turn-local identity, and status.

The current Owner uses the same scoped timeline grant for both steps and
replies. The existing `timeline_head` SSE event asks clients to read the page
again, including updates to an entry with the same inbox ID. The persisted
page supplies the steps after browser or Owner restart, on either ingress.
A completed external turn can also supply steps from its verified public reply
record. When a prior Owner recorded exactly 64 steps, the page adds a sealed
tail only if the verified projection matches all recorded entries in order and
status. This recovery leaves the journal intact. Imported text-only messages
keep their existing shape.

Deploy the Chat client before Owners can emit more than 64 steps. Keep that
client when rolling Owners back. An Owner version that validates two-digit
step IDs can only read an Agent journal with no three-digit step IDs yet.
The first write beyond the old journal constraint upgrades the table in the
same SQLite transaction as the new step.

### Live Chat roster metadata

The existing Node bearer authenticates `GET /api/node/chat/live/agents`.
An entry requires a signed operator grant and an active current Owner
transaction. The Owner sends its verified legacy alias, canonical UUID, Node
and generation, as well as its specific submit and stop capabilities. An
unavailable or unconfigured Owner contributes no writable entry.

For current Agent metadata, set `--live-chat-labels-file` under the Gateway
home. The optional, owner-owned mode-0600 JSON file has an `agents` list.
Each row has the Agent UUID in `agent`, the approved decimal string in `alias`,
and the current roster owner in `node`. Optional fields are `label`,
`llm_model`, `reasoning_effort`, `spawned_at` (a UTC timestamp), and
`parent_alias` (a decimal string). An optional `ancestors` list gives up to
32 approved visible ancestors in parent-to-root order, each with `alias`
and optional `label`. The first ancestor must match `parent_alias`. These
fields are applied only to authenticated roster entries whose UUID, alias
and owner match. Ancestors without their own roster entry are display-only
and metadata never changes Agent permissions.
All live roster, send, read and stop operations require their existing grants.

After an explicit external harness handoff, the current Owner can include an
`owner_model` object with the model and reasoning effort from the active
external profile. A null effort uses that profile's default. Current Chat
uses this pair for display in preference to the imported model metadata. Rows
without a handoff keep their existing metadata.

The same roster entry can include `active_schedules` from its current Owner.
Platform entries cover schedules owned by that Agent which are enabled and
neither completed nor cancelled. Each entry carries its identifier, name,
status, trigger, and known next launch. Verified live Harness timers use
an opaque external identifier and a generic display name. The payload
contains only display metadata. Machine schedules are outside this read,
even if they send messages to the Agent.

An empty list means the current Owner has a verified empty Agent schedule
projection and no observed live timers. When platform coverage is unavailable,
the Owner can still return verified live Harness timers. When neither source
can provide evidence, the field is omitted and the roster entry remains
available. Existing signed grants govern the field. Updated ingress Owners
request it on the current capabilities operation and fall back to the old
capabilities shape when speaking to an older Owner.

Live actions use the ordinary `/api/node/agents/{uuid}` routes with the expected
current generation query on timeline, inbox and cancel. The Owner uses its ordinary
transaction, current signed placement, and operator grant on each action. The
descending live timeline carries its own `before_id` cursor. A missing grant
prevents access to the conversation through this router.

### Browser sessions

Pass `--browser-origin` once for each exact public browser origin using this
Node gateway. HTTPS is required except for an explicitly enrolled HTTP
loopback origin. The same-origin frontend sends `X-Meiva-Browser-Origin` on
Node requests. Forward it through the proxy, together with the browser's actual
`Origin` for writes. Do not use the rewritten upstream `Host` to select an
origin or enable CORS for these routes.

The login form submits the existing Node bearer to `POST /api/node/auth/login`
over the same origin. A successful exchange returns a host-only `HttpOnly`,
`SameSite=Strict` session cookie on `/api/node`, with `Secure` on HTTPS. The
name is `meiva-node-session-` followed by the first 16 hex digits of the SHA-256
of the configured origin, and has the `__Secure-` prefix on HTTPS. At a proxy
serving several same-host ports, forward only the cookie for the matching
origin. Allow `Set-Cookie` on login and logout, and treat all three session
resources as uncacheable.

`GET /api/node/auth/check` restores the browser session after reload.
`POST /api/node/auth/logout` revokes it on the Gateway. Each session expires
24 hours after issuance or when the Gateway restarts. The opaque cookie
cannot authorize another origin or be forwarded to the Owner. Existing CLI
clients still authenticate with their normal Node bearer.


### Current workspace documents

`GET /api/node/agents/{uuid}/workspace/{to-user|ongoing}?generation=<generation>`
reads the corresponding `to_user.md` or `ongoing.md` from the current Owner's
configured workspace. A valid operator credential and a signed `workspace_document`
action for the exact ingress, Owner, Agent and placement generation are both
required. Add the action to the existing grant before signing it again. A grant
with the new action requires the matching release on both enrolled peers.

The Owner reads only the fixed root Markdown file, up to 1 MiB of UTF-8. All
workspace directory components and the file itself must be free of symlinks;
non-regular or multiply linked files are refused. An absent file produces null
content and modification time. An empty file has empty content and its UTC
modification time. Reads do not open linked resources or persist output.

### Files linked from Chat

`GET /api/node/agents/{uuid}/files/{content|raw}` can include `source_item_id`
and the link's original Markdown destination in `path`. The current Owner
checks that the file was linked from a published assistant message in that
Agent's conversation at the requested placement generation. This includes
imported assistant messages. The enrolled ingress and current Owner must both
have signed `timeline` and `workspace_files` permissions for that placement.
The ingress uses its existing relay to the Agent's current Owner. That Owner
resolves the file on its own machine. A link cannot select a different Agent
or machine, and the Owner does not relay the file read to another host.
The source does not grant directory listing. Each `raw` page repeats the same
source and path with the returned version and offset.

During a rolling upgrade, update the Owners on both sides of each relay first,
then the Node gateways, then the Chat frontend. Requests without a source
retain the existing workspace-only behavior and relay payload.

### Chat visibility and unread state

`POST /api/node/agents/{uuid}/view?generation=<generation>` sends a Chat view
command to the current Owner. Include an `operation_key` and the action below.
The Owner returns the committed display state and the operation key.

| Action | Command fields | Effect |
| --- | --- | --- |
| `set_chat_visibility` | `hidden` | Change the sidebar display preference. Direct access, placement and in-flight work are unaffected. |
| `advance_chat_seen` | `up_to_id` | Advance to an observed live publication ID, sent as a decimal string. Opening imported history does not move this cursor. |
| `mark_chat_unread` | None | Add a manual unread marker, including when the conversation has no live reply yet. |
| `clear_chat_unread` | `observed_revision` | Clear the observed manual marker without clearing a newer marker set elsewhere. |

The same operator principal is used through any ingress. An Owner writes through
its current placement transaction. SQLite retains the visibility preference and
the existing publication read state and receipts across Owner restarts. The
sidebar filters hidden conversations without rewriting lineage. The existing
Display preference can show hidden rows and open their **Unhide** action.

For a release, generate an updated signed `operator_peer_grants` document for
each enrolled ingress, current Owner, Agent and placement generation that should
offer these controls. Keep its previous actions and append only the approved
actions from this table. Install the same signed scope at the ingress and the
Owner after deploying compatible code at both ends. A timeline-only grant
cannot mutate Chat view state. The live roster advertises only the new
capabilities actually granted. This grant plan leaves Agent SDK permissions
and notification delivery outside the Chat view path.

### Live Chat timestamps

Live timeline entries can carry `input_created_at` and `reply_created_at` in
ISO 8601 UTC. The Owner records the first inbox acceptance time with the
receipt transaction. Older operator Chat entries can use the provider's timestamp when a
sealed input is proven to belong to the same turn. The reply uses the
matching durable publication's creation time. Each field is absent without
its corresponding time evidence.

### Prior conversation messages

The existing scoped Node timeline may include `prior_messages` before live
entries. Only a signed operator `timeline` read with the exact current
`generation` can receive it, on the first ascending page or on the oldest
descending page (when `next_before_id` is null). These messages have separate
IDs and never move a live cursor or enter the inbox.

The Owner reads operator-imported rows from `owner_prior_chat_messages` in the
existing Agent SQLite database. The table has no execution consumers. Imports
use one transaction and contiguous `position` values from 1, with each row
bound to the Agent UUID and generation. A row carries a separate 64-digit
lowercase hexadecimal `id`, a `user` or `assistant` role, nonempty `content`,
and an RFC 3339 UTC `created_at`. Reads require chronological order and unique
IDs, and are limited to 4,096 rows and 2 MiB of UTF-8 content. An absent table,
empty selection, or invalid batch leaves the optional field absent. Ordinary
live timeline reads never install or write this table.

Clients can opt into bounded history pages by sending `before_prior_id=latest`
on a descending timeline request with the current generation. The oldest
live page then includes the newest prior messages in chronological order and
`next_before_prior_id` (null after the oldest prior message). Each prior page
contains at most 64 messages and 2 MiB of UTF-8 content.

For older prior messages, send the returned cursor as `before_prior_id` with
`order=desc` and the same generation. Omit live cursors. The response has
empty live `entries` and a null live cursor. A cursor binds the Agent,
generation, imported tail, and previous page boundary. A moved tail or
boundary returns 409 with `prior_cursor_stale`. Fetch the initial page to
resume after an import changes. Preserve rows and their positions after
publication, and append new rows in one transaction with continuous positions.
Clients that omit `before_prior_id` keep the existing timeline and
single-batch prior message behavior.

### Current conversation questions and quotes

An authenticated browser reads `GET /api/node/agents/{agent}/questions?generation=N`
within its signed timeline scope. It submits the complete observed open set
to `POST /api/node/agents/{agent}/questions/answers?generation=N` with
`operation_key` and `answers`. The answer uses the signed send scope and a
current Node operation key. If the open set changed, the Owner returns
`409 questions_changed` with the current open set. The Owner commits question
resolution, one chat inbox fact, and its receipt in the same Agent SQLite
transaction. Repeating the same operation returns its original inbox ID.

A scoped Chat send may carry a `quote` with `source_item_id`, `role` and
`text`. The Owner checks the source in the same Agent and generation under
the operator timeline and send scopes. Sources include imported visible
messages, committed user inputs, and verified published replies. The
selected text is sent as a user-supplied snapshot separate from the new
message, and the ordinary timeline renders the quote using its source
locator. An assistant source must match the completed turn and its committed
publication. This identity check does not open the provider transcript.
The citation retains the selected snapshot when the original body becomes
unavailable after compaction or a harness change. The quote participates
in the send receipt's content digest.

### Owner Chat attachments and workspace files

The current Owner serves workspace files through the Node gateway. A
`workspace_files` action in the existing signed operator grant permits
`GET /api/node/agents/{agent}/files/{list|content|raw}` for the exact Agent
and generation. Listings are bounded, paths stay inside that Agent's
configured workspace, and hidden entries, symbolic links, special files and
hard-linked files are refused. Private upload assembly files do not appear in
the tree. Text up to 1 MiB is available in the file viewer. Binary and larger
files up to 50 MiB are downloaded in 3 MiB windows with a pinned file version.
A file that changes between windows requires a fresh download.

Using Chat attachments requires both `attachment` and `send` in the signed
operator grant. The browser sends bounded parts to
`POST /api/node/agents/{agent}/attachments/{attachment}/parts`. The Owner
keeps incomplete uploads in that Agent's SQLite, validates the whole-file
SHA-256, and accepts exact part retries. An abandoned upload can be
discarded. Each Chat submission binds its ordered `attachment_ids` into the
existing inbox receipt. Accepted files become available to the Agent at
`uploads/<attachment UUID>/<name>` in its workspace. The Agent's input names
those paths. The Owner never replaces an existing different file at that
path. An exact replay returns the original receipt.

Claude, Codex, and Antigravity carry recognized PNG, JPEG, GIF, and WebP
attachments as native image blocks when they fit the delivery limits. The
Owner reads the original bytes from the accepted inbox's attachment storage
and still supplies the workspace path. At most 5 MiB per image and 6 MiB per
turn are inlined. This leaves half the 16 MiB Owner record window available
after base64 encoding. Antigravity uses 2 MiB total to fit its 4 MiB native
input scan, and uses workspace paths when the ACP peer explicitly disallows
image prompts. Other attachments, mismatched formats, and larger images remain files
in the workspace.

Chat timeline items carry attachment metadata. Authenticated reads of
`GET /api/node/agents/{agent}/attachments/{attachment}` serve the staged
bytes without exposing a server path. Agent replies can link to existing
files with Markdown, for example `[Report](./report.md)` or
`![Plot](./plot.png)`. The original Chat opens or previews these through
the signed workspace read. Claude, Codex, and Antigravity are instructed to
use workspace-relative links. These links resolve against the current workspace
file. A removed or renamed file is unavailable at its old link. The browser
uses its authenticated same-origin request and holds the result as an object URL. The relay continues to sign
each request and response. Operator grants for timelines or fixed workspace
documents alone do not authorize these file operations.
