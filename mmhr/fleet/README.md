# Host Local API and Fleet

A [Host](../../docs/conventions/architecture/vocabulary.md) owns its local
`host.db` and `agent.db`, agent lifecycle, ARP, projections, schedules,
notifications, activity, subscription balance samples and probes, chat views,
uploads, sidecars and release engine. The Host Local API combines these local
application operations with the existing typed `/host-local/*` bindings.
An admitted Peer request calls the receiving Host's local operation. The write
and its receipt belong to the Host transaction.

The [MMHR composition entry](../deploy_tools/composition/host_runtime.py) binds the Host
and attaches Fleet when the bootstrap enrolls peers. Fleet depends on Host
operations through the [manifest](../meizel.toml). The local API serves with
zero enrolled peers and uses the local bearer. The private listener uses the
cluster bearer and checks peer admission and target scope.

## Fleet responsibilities

1. Enrolled endpoints, mutual peer authentication and incoming admission.
2. Gathering reads (`ask.ask_all`), bounded by one 4-second deadline, with
   sorted `unavailable_hosts`. Each successful responder contributes live rows.
   Every peer that fails or misses the deadline is logged at `WARNING` with its
   Host name, the read path, the elapsed time and the failure type.
   The open conversation alone relays disposable SSE drafts and invalidations.
3. One target and one attempt for each write. Failed proof of a commit yields an
   unconfirmed result.
4. Numeric aliases. A Host claims the smallest free alias with all Hosts, and
   settles it only when every one has reserved it (`aliases.py`); a number never
   changes, and the Host an Agent is on has its number. Nothing is claimed while a
   Host is silent, or while two Hosts are configured with different members: the
   error names which Host lacks which.
5. Subscription balances are read when a page asks. The browser snapshot
   answers from stored readings at once; for each account whose reading is five
   minutes old it then asks one of the Hosts logged into that account, chosen at
   random, to read it, and the next one if that fails. One probe per account is
   in flight at a time. Nothing is probed while no page is read.
   The Host that stores a new reading says so on the Agent list stream, and the page reads again.
6. A schedule belongs to the Host it is on. Hosts do not coordinate schedules:
   the same name may be enabled on any number of them.

Release updates across Hosts are not a Fleet route: `meiva update --all` calls
each Host's `meiva-root` (see the
[runbook](../../docs/conventions/runbook.md#updating-a-networked-cluster)).

## The four kinds of cross-Host operation

Every operation that involves another Host is one of four kinds, and the
function it calls in [`ask.py`](ask.py) names the kind. Only that module and the
peer exchange call `post_peer`; the two held streams (conversation and file) are
the listed exceptions (`[single-owner.peer-request]` in `meizel.policy.toml`).

| Kind | Function | A Host that does not answer | Operations |
|---|---|---|---|
| Owner: each Host runs its own | `find_owner`, then `ask_owner` | Matters only if it may be the owner | Messages, status, last message, interrupt, spawn and create on a named Host, the web's reads and writes of one Agent, conversation and file streams, one Host's schedule actions |
| Gather: ask all, show what arrives | `ask_all` | Named in `unavailable_hosts` | Rosters, Agent directory and search, subtree activity, notifications, schedule list, create-Agent options, usage and attention, stored balances and the accounts each Host is logged into, copying settled aliases (at Host start and when woken, never on a timer) |
| Any: whoever can | `ask_any` | The next one is asked | Reading one subscription account's balance |
| All required | `require_all` | The operation is refused and names it | Claiming an alias |

`meiva update --all` also needs every Host while it stages; it calls each Host's
`meiva-root` rather than a peer route.

**Finding the owner.** A Host answers for the Agents it runs without asking
anyone. Otherwise the first Host that claims the Agent wins and unrelated Hosts
are not waited for. "Nobody has it" is concluded only when every Host answered.

**A failed `ask_owner`** is one of three: not delivered
(`PeerUnreachableError`, no connection was made), refused (`PeerRefusedError`,
the Host says it took nothing) or unconfirmed (`PeerUnconfirmedError`, the
request may have taken effect). Nothing is retried or sent later. A route that has
acted must therefore not answer with a refusing status, also when its reply cannot
be sent.

**Two claims to one thing** are an anomaly. Lists, rosters and notifications show
one of them, chosen by freshness and content so every Host picks the same, and
log a warning.

## The held Agent list

`GET /api/chat/live/agents/stream` ([roster_stream](user/roster_stream.py)) is the
Agent list as a stream that a page keeps open. Each Host owns its own part and is read from
as such (`stream_owner`), but the reply stays open and says again what changed.

- The first `roster` frame is the whole list (`reset`), later ones carry changed rows and
  `removed` ones. `hosts` gives each Host's change count and release. For notifications,
  schedules (their rows and runs) and stored subscription balances the stream only sends
  `changed`; the page reads them through their own routes.
- The page's Host holds one stream to every other Host, however many pages are open, and
  ends them a few seconds after the last page leaves. A peer passes on nobody else's part.
- What a peer said lasts as long as its stream. A Host that does not answer leaves the
  list, is named in `unavailable_hosts`, and is dialled again with a growing delay.
- A Host reads nothing on a schedule. It reads again when one of its databases commits, when
  an in-memory source of a row changes
  ([roster_changes](../agent_host/invocation/roster_changes.py)), or when something shown
  expires. A new in-memory source must report its writes there.
- What it read of an `agent.db` is kept until a commit to that database is heard, and all of them
  are read once before the Host is ready. What another process writes there is not seen until the
  Host's own next commit to that database, or a restart. Code that puts such a file in place says so
  (`HostLocalWrites.database_placed`).
- Opening a stream to a peer, or receiving one, is how two Hosts learn of each other again,
  so both ends then retry what waits for a Host, such as an alias.
- A browser allows six HTTP/1.1 connections to one origin. The list stream holds one of
  them and an open conversation another, in each tab; a hidden page closes its streams.

## Delivery semantics

**Effectively-once** means repeated delivery of the same operation and
`operation_key` produces one effect at the target. Reusing a key for a different
payload fails where the target records the payload digest. Natural idempotence
means repeating a specific request leaves the same application state.
**At-most-once** means the router sends a keyless mutation once and reports an
unconfirmed outcome on a lost response. **At-least-once** means a durable sender
may redeliver. A caller that repeats an Agent message with the same operation key
gets the stored receipt from the target, so it is applied once.

| Cross-host write | Classification | Target contract |
|---|---|---|
| User chat send, including quotes, direct SDK or MCP message delivery, and attached message send | Idempotent | The target inbox transaction deduplicates by `operation_key`. Browser submits use the client message ID as the key. |
| Composer compact command | At-most-once | The Host coalesces the key while the command is pending in memory. A later repeat can compact again. |
| Browser cancel and SDK/MCP interrupt without a reason | Idempotent for the same selected turn | Cancellation targets the specified or snapshotted turn. A new interrupt may select a different turn. |
| SDK/MCP interrupt with a reason | Idempotent | The target uses the operation key to identify the reason submitted to its inbox. |
| SDK or MCP remote agent spawn | At-most-once | The target commits a new agent and assigns its alias. A lost response can leave a created child. A step that fails after the commit is reported in `unfinished` of the reply, never as a refusal. |
| Answer questions | Idempotent | The target commits the answer receipt and notification inbox input under the supplied key. |
| Attachment staging and discard | Idempotent | Fixed attachment IDs and offsets identify the staged data. Discard removes staging for the specified ID. |
| Set label and set chat visibility | Idempotent | Absolute assignments converge on the requested label or visibility. |
| Advance chat seen and clear chat unread | Idempotent | Seen advances monotonically. Clear affects only the supplied unread revision. |
| Mark chat unread | At-most-once | The target allocates a manual unread revision. |
| Configure or restart an agent | At-most-once | Runtime configuration can schedule a harness transition. |
| Schedule create | At-most-once | Creation allocates an ID. The current create bindings are Host-local. |
| Schedule start and run now | At-most-once | Starting recomputes the next due time. Running now can create an execution. |
| Schedule stop and delete | Idempotent for final state | Stop disables the existing schedule. Delete removes it. Repeating a delete can report absence. |
| Copy settled fleet aliases | Idempotent | A settled UUID and alias pair converges. A copy keeps the local settled pair on conflict and a new claim refuses the conflicting peer table. |

Timeline, activity, commands, workspace file reads, steps, open questions, status,
roster, balances, notifications and schedule list/item/runs/logs are reads.
Local OAuth, client-inbox acknowledgement, webhook subscriptions, steps writes,
focus and the schedule engine's own execution stay at their respective Hosts.

See the [capability table](../agent_host/invocation/host_runtime/capabilities/README.md)
for the typed application bindings.
