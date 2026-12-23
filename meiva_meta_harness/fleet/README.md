# Host Local API and Fleet

A [Host](../../docs/conventions/architecture/vocabulary.md) owns its local
`host.db` and `agent.db`, agent lifecycle, ARP, projections, schedules,
notifications, activity, subscription balance samples and probes, chat views,
uploads, sidecars and release engine. The Host Local API combines these local
application operations with the existing typed `/host-local/*` bindings.
An admitted Peer request calls the receiving Host's local operation. The write
and its receipt belong to the Host transaction.

The [MMH composition entry](../deploy_tools/composition/host_runtime.py) binds the Host
and attaches Fleet when the bootstrap enrolls peers. Fleet depends on Host
operations through the [manifest](../meizel.toml). The local API serves with
zero enrolled peers and uses the local bearer. The private listener uses the
cluster bearer and checks peer admission and target scope.

## Fleet responsibilities

1. Enrolled endpoints, mutual peer authentication and incoming admission.
2. Concurrent snapshot reads, bounded by one 4-second deadline, with sorted
   `unavailable_hosts`. Each successful responder contributes live rows.
   Every peer that fails or misses the deadline is logged at `WARNING` with its
   Node name, the read path, the elapsed time and the failure type.
   The open conversation alone relays disposable SSE drafts and invalidations.
3. One target for each write. Failed proof of a commit yields an unconfirmed
   result. A verified `not_home` refusal proves the attempt applied nothing and
   permits fresh resolution and one new attempt on paths that support it.
4. Global numeric aliases from non-overlapping Host ranges.
   `host_agent_numbers` records them, learned ones included; a number never
   changes. Current
   availability and placement come from live Host reads.
5. Shared-account probe scheduling for Codex and Antigravity. Before a
   background usage probe for a recognized account, Fleet pulls balances from
   enrolled peers whose Node names sort before the local Node. A recent reading
   for the exact provider and account defers the local probe. It must be less
   than five minutes old, within its expiry, and have windows with any
   advertised reset still ahead. The shared read deadline is 4 seconds.
   Without qualifying evidence, the Host proceeds with its probe. The policy
   permits duplicate attempts when Hosts start together or peer reads fail.
   Local balance collection remains Host-owned.
6. Single-owner host schedules. Schedules absent from
   `peer.single_owner_schedules` are per-host and may be enabled on any number
   of Hosts independently. A host schedule listed in
   `peer.single_owner_schedules` (`name -> owner_host`) is fleet single-owner:
   enabling it on more than one Host or on a Host other than its designated
   owner is reported in `unavailable_scopes` when aggregating Fleet schedules
   and rejected by `assert_single_owner_schedules`.

Release updates across Hosts are not a Fleet route: `meiva update --all` calls
each Host's `meiva-root` (see the
[runbook](../../docs/conventions/runbook.md#updating-a-networked-cluster)).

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
| SDK or MCP remote agent spawn | At-most-once | The target commits a new agent and assigns its alias. A lost response can leave a created child. |
| Answer questions | Idempotent | The target commits the answer receipt and notification inbox input under the supplied key. |
| Attachment staging and discard | Idempotent | Fixed attachment IDs and offsets identify the staged data. Discard removes staging for the specified ID. |
| Set label and set chat visibility | Idempotent | Absolute assignments converge on the requested label or visibility. |
| Advance chat seen and clear chat unread | Idempotent | Seen advances monotonically. Clear affects only the supplied unread revision. |
| Mark chat unread | At-most-once | The target allocates a manual unread revision. |
| Configure or restart an agent | At-most-once | Runtime configuration can schedule a harness transition. |
| Schedule create | At-most-once | Creation allocates an ID. The current create bindings are Host-local. |
| Schedule start and run now | At-most-once | Starting recomputes the next due time. Running now can create an execution. |
| Schedule stop and delete | Idempotent for final state | Stop disables the existing schedule. Delete removes it. Repeating a delete can report absence. |
| Learn a remote numeric alias | Idempotent | The same verified UUID and alias pair converges. Conflicting pairs fail. |

Timeline, activity, commands, workspace file reads, steps, open questions, status,
roster, balances, notifications and schedule list/item/runs/logs are reads.
Local OAuth, client-inbox acknowledgement, webhook subscriptions, steps writes,
focus and the schedule engine's own execution stay at their respective Hosts.

See the [capability table](../agent_host/invocation/host_runtime/capabilities/README.md)
for the typed application bindings.
