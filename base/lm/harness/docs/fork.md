# Forking an external harness agent

[Provider harness](harness.md) supports same-machine forks of Claude Code,
Codex and Antigravity sessions through `meiva.agents.spawn(fork_from=...)`. The
child resumes an independent provider session in its own workspace. Meiva
Harness forks pin and seed a root checkpoint and keep the normal interrupted-tool
repair when the copied checkpoint is mid-turn.

## Birth

A keyed Gateway request recovers an existing creation receipt before resolving
a mutable source. Without an explicit machine, External forks target the
source machine and Native forks use the spawner's machine or the Gateway.
For a new External request, the source runner returns the
session ID from its local registry after checking the provider record on disk.
The read-only check verifies a Claude transcript message or the Codex rollout
header in the configured provider home. For Codex paginated history it follows
`session_meta.history_base` through unique, identity-matching JSONL rollouts,
including archived and compressed ancestors, and checks each referenced byte
cutoff. The probe budgets 16 MiB across 32 rollouts, including both compressed
and decoded bytes for compressed ancestors. Plain rollout cutoffs may reach
the 256 MiB clone evidence limit. These bounds keep birth independent of source
history size and cap the work on long or malformed chains. An unprovable chain
or stale registry entry fails before any child row is written.
The birth transaction locks the source and
checks harness, machine, and placement revision. The row, pinned session ID,
unique clone operation ID, audit and first `kind='fork'` identity inbound
commit together. Tail skills ride on that inbound ahead of any prompt.
External birth copies no graph checkpoints, publications or input ledger.

The `20261128T155000_external-fork-birth` forward marker enables explicit fork
sources. Startup and ordinary apply accept the pre-expansion schema and
preserve existing checkpoint pairs. Until the marker applies, new External
births store a versioned provider-source envelope in the historical paired
field. The envelope carries the same pinned locator, source machine and unique
clone operation as the expanded columns. Existing historical External pairs
without an envelope still use the provider registry at first start. An
expanded reader supports both formats after migration. The first actual copy
still proves the context cut independently of how birth stored its locator.
See forward migrations.

## First provider clone

A local journal reserves the operation before invoking the provider and
associates it with the source session, child agent and working directory.
The first clone can only run on the machine pinned at birth. Across machines,
transfer requires a bound provider clone and carries its transcript.
The first actual copy takes the context cut. Source history added after birth
can be inherited when it is present at copy time.

| Provider | Logical context cut | Physical effect floor |
|---|---|---|
| Claude Code | The pinned Claude Agent SDK runs its offline fork transform through its file-backed staging store. The host checks new UUIDs, `forkedFrom`, parent and compact pointers, retained content and replacement records against a complete parent prefix. | The verified complete child transcript is installed under the child's actual workspace project in the Claude store. Its length and digest anchor the floor before opening the client by child session ID. |
| Codex | `thread/fork` returns the child's ID and source ID. The full paginated child history proves ordered parent turns and items and supplies the child snapshot for the digest. An active source may grow past the end of that snapshot. | In paginated mode, the floor covers the child's verified structural rows. In legacy mode, the copied records must match the normalized, ordered parent rollout prefix and inherited turn anchors through the child's structural settings record. Both modes require explicit child attribution for any rows already beyond the floor. |
| Antigravity | ACP `session/fork` names the source conversation and the child `cwd`, MCP servers and metadata. It returns the new active child conversation ID, which is immediately ready for prompts without replaying inherited history; the source is unchanged. The adapter requires `agy` 1.5.23 or later and an advertised `agentCapabilities.sessionCapabilities.fork`. | The verified child transcript (`transcript_full.jsonl`, or the lite transcript when only it exists) must exist, end on a complete row and parse as JSONL. Its bytes anchor the floor before the child binding is published; the session's first prompt fences the inherited transcript at that startup prefix. |

Codex legacy rewrites the outer rollout timestamps and drops ordinals. Its
replay also omits turn context, item-completed events and additional-tool
response rows. The prefix comparison accounts for those omissions and the
provider's serialized defaults while matching the retained payloads in order.
Unproven, partly written or parent-attributed rows beyond the floor block
the first resume and leave the original intent pending. Antigravity records a
receipt with the child conversation ID before verifying the transcript, so a
retry after a lost reply verifies the same child instead of forking again; a
reserved attempt without a receipt refuses another fork.

Codex defers automatic goal continuation on the fork request so a copied goal
cannot initiate a call before proof. A complete provider reply can be recovered
by its original Codex thread ID, and a Claude staged copy can be recovered from
its unique file. If neither proof nor the original reply is available, the
operation remains `clone_unknown`. Re-entry does not issue another clone.
An already sealed clone resumes idempotently, including after a crash before
the registry is materialized. The effect floor is published before the registry
door exposes the child session.

The logical history budget is 256 MiB, matching the Codex frame limit. Each
Codex response requests 32 turns, with at most 512 pages per thread. These
bounds prevent first-start evidence from holding unbounded memory or following
a cursor forever. Oversized or ambiguous evidence requires a recoverable
operator review of the original operation.

## Attribution and cache

The fork's identity inbound and prompt follow the sealed prefix. The prefix
is readable as context and historical conversation. Publication, input and
usage effects stay with their originating session. The child reads its own
rollout after its physical floor and ignores replayed inherited Codex turn IDs.
Its own first model call still has ordinary usage attribution.

Claude's model and system prompt are inherited so the provider can reuse a
cached prefix. Codex may bill reading the inherited context on the first
child call under its normal pricing. The [fork decision record](../../../../docs/decisions/agents/graph/2026-11-11-external-harness-fork.md)
records the original provider cache measurements.
