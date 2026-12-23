# External harness CLIs own their truth; the host delivers, supervises and projects

The current implementation uses [managed harness sessions](../../base/lm/harness/docs/host-turn.md).
Input-origin and autonomous turns share the same durable projection and publication sequence.
The implementation milestones below record the earlier rollout.


## Context

An external harness agent (Claude Code, Codex, Antigravity) runs inside the agent's own CLI
process. The CLI keeps a durable record of everything it did: Claude's JSONL transcript, the
Codex rollout, and the Antigravity transcript. Since the host runtime arrived, the host has
also run a second turn state machine over that record:

- per-agent admission (one `RUNNING` host turn blocks the inbox);
- chat-only steering reservations;
- host-authored `harness_turn` inbox rows for turns the CLI started by itself;
- byte-span floors and digest proofs that gate a turn's settlement;
- three-way recovery with a quarantine state that parks the inbox;
- a resident pool that kills CLIs after a 4 h idle TTL or at an LRU bound of 32.

Codex still opens and closes its app-server once per host turn.

One principle is the constraint here: each CLI manages its own state and always owns the
source of truth. The host is the outer communication layer and translates the CLI's records.

Probes of Claude Code 2.1.322 on 2026-12-18 (stream-json in and out, `--replay-user-messages`,
inputs carrying our `uuid`) measured the CLI behaviour this decision rests on.

**Queueing and merging.** The CLI queues every stdin message and never rejects one.

- A message that arrives during a turn joins that turn at the next tool boundary. The record shows
  it as `attachment.queued_command.source_uuid`.
- With no tool boundary it runs as the next turn, in FIFO order.
- One result can cover several inputs, and the model may answer only the newest of them.
- stdout reports `command_lifecycle` (`queued`, `started`, `completed`, `cancelled`) for each uuid
  we supply.

**Turns it starts itself.** When background work finishes, the CLI starts its own turn. The record
marks it as a `user` row with `origin.kind = "task-notification"`, and an input of ours can join
that turn.

**stdin EOF.** On EOF the CLI drains its queue and its background Bash and async sub-agents, runs
the turns those report in, and then exits on its own.

**In-band interrupt.** The interrupt cancels only the current command. Background work and queued
messages survive, and the queued messages start at once (`still_queued` in the interrupt
response).

**The queue is not durable.** If the CLI dies, a message that was enqueued but never dequeued is
lost, and `--resume` does not revive it.

**De-duplication across `--resume` is partial.** It covers only uuids recorded as `user` rows. If
an input that was consumed mid-turn is sent again, it runs a second time, because the record holds
it only as a `queued_command` attachment.

**Cost of a resident CLI.** An idle CLI holds a sizeable amount of memory (hundreds of MB RSS). A
cold `--resume` takes several seconds to reach `init`.

## Decision

1. **Truth is split by who can know it.**
   - The CLI record is the truth for what happened: turns, the inputs a turn consumed, replies, tool
     work, interruptions, and turns the CLI started itself.
   - The host keeps as truth only facts the CLI cannot know:
     - the inbox (what was asked of the agent);
     - the agent's session binding (harness, session id, record location);
     - the processes the host started, which serve as the writer fence and as the SDK auth subject
       (process-scoped);
     - the Antigravity input ledger, because the Antigravity record carries no client input id;
     - the stop records of rule 5.
2. **Host turns, replies, work steps and "consumed" markers are a projection.** They are keyed by
   record row identities: the opening row, the `queued_command` source uuids inside the span, and
   the closing row. The projection lives in `agent.db` as a cache that can be rebuilt from the
   record, and it carries a `projection_version`. stdout events feed only live drafts.
   - A turn the CLI started itself is a projected turn with a CLI origin. It is not an inbox row.
   - A merged input takes its reply from the turn that consumed it.
   - The UI, the timeline and replies read the projection. Full detail is read through from the
     record.
3. **Delivery is admission-free.**
   - Each inbox row carries the sender's per-message `delivery` choice: `steer` (the default) or
     `queue`.
   - Inbox delivery has two primitives: **enqueue** appends every incoming message, whatever its
     mode, to the agent's pending queue in arrival order; **flush-now** asks the running harness
     to take all pending messages at its next tool-call boundary. `queue` is enqueue only;
     `steer` is enqueue plus flush-now.
   - On a flush every pending message — earlier `queue` rows included — is delivered together in
     arrival order under its deterministic uuid (`key_uuid(operation id)`), so the order the agent
     receives equals chronological order and the timeline shows the same order; nothing jumps
     ahead. Messages arriving after a flush stay pending until the next `steer` or the turn's end.
     The CLI queues and merges what it receives.
   - A pending queue on an idle agent starts one turn together. All messages still pending when a
     turn ends start the next turn together in arrival order; they do not start one turn each.
   - The host delivery loop implements this rule: it writes the whole pending queue to the
     harness together on a `steer` flush, holds new `queue` rows while a turn is open, and starts
     the next turn with every still-pending row together in arrival order after that turn closes.
   - The host keeps the generation and freeze check at delivery time, and keeps the writer fence
     before it spawns a CLI.
   - Before any redelivery (a start, a restart, a resume) the host checks the record. An input is
     consumed when its uuid appears as a `user` row or as a `queued_command.source_uuid`. Every
     unconsumed inbox row is then sent in inbox order. CLI de-duplication is never relied on.
   - Merge semantics are accepted as the CLI defines them: several inputs can become one turn with
     one answer.
4. **Our own parser failing never blocks an agent.**
   - A record shape the projector cannot read leaves a projection gap with an alert and a link to
     the raw record.
   - The inbox and the CLI keep running.
   - A turn with no closing row is projected as interrupted once its process is gone. Such a turn is
     never replayed: the CLI marks its input consumed.
5. **The host owns CLI lifetime, and stops a CLI gracefully.**
   - The host starts the CLI on the first input it must deliver.
   - It reclaims an idle CLI 30 min after the last activity. Idle means no open turn, no background
     task and no input in flight. Reclaiming closes stdin, so the CLI drains and exits by itself.
   - There is no count cap at first. The host records CLI memory so the effect can be measured.
   - Before a host restart, a deploy or a CLI version upgrade, the host runs one graceful stop
     protocol:
     1. Interrupt the current command in band. The in-band interrupt primitive does this without killing
        background work.
     2. After a bounded wait, close stdin. Terminate after a deadline only if the CLI is still
        running.
     3. Record what was stopped: the interrupted command or turn, and the background tasks that
        were running and are now lost.
     4. Inputs that arrive while the CLI is down stay in the inbox. Each is also recorded as having
        arrived during that stop window.
     5. After the restart, start the pinned CLI version with `--resume`. Deliver one System Note
        first: inbox kind and principal `system`, which the CLI sees as an ordinary user message.
        The note says that a restart, upgrade or deploy interrupted the agent, what was
        interrupted, which background tasks stopped, and that the agent should now continue.
        Then deliver the pending inputs in order, with the record check of rule 3.

     The protocol also covers every other host-initiated kill: transfer or freeze, a change in the
     CLI's launch shape, and memory pressure. It replaces the background-stopped notice
     and the deploy-interrupt restart note. Only one notice mechanism remains.
   - An interrupt does not drop queued messages; the CLI default applies.
6. **CLI versions are pinned per release.** The host launches the release's pinned binary. A version
   bump is gated by a regression over recorded transcript fixtures that cover queueing, merging, a
   CLI-origin turn, an interrupt, a crash and resume, sub-agents and compaction.
7. **Every harness follows the same model.**
   - Codex becomes resident, like Claude, so its `unified_exec` commands and `spawnAgent` children
     survive the turn. Its rollout is projected, with attribution by `client_id`.
   - Antigravity keeps its input ledger. Its background publications move into the same projection.

### Superseded parts of earlier decisions

- From [the five-station architecture](2026-12-17-five-station-post-pg-architecture.md), Station 2
  turn recovery and the Wave 3 recovery item:
  - For external harnesses, recovery is a projection of the record tail plus redelivery of
    unconsumed inputs. It is no longer a settlement of host turn claims.
  - `EXECUTION_UNCERTAIN` and the quarantine park no longer apply to external harnesses (rule 4).
  - Writer isolation remains, as process supervision before a spawn.
  - The Native harness keeps its checkpoint-based recovery.
- The CLI-started turn as a `harness_turn` inbox row with a record proof: replaced by the
  projected CLI-origin turn of rule 2. Merged migrations stay; existing rows are hidden by kind.
- The deploy-interrupt note and the background-stopped notice: replaced by the System Note
  of rule 5.
- A restart interrupts after a grace and resumes by a note
  stays the model for the Meiva harness. Rule 5 is its counterpart for external CLIs.

## Alternatives rejected

- **Keep the host turn state machine (the current main).** It runs a second scheduler over the CLI's
  queue. It holds inputs while the CLI's own turn runs, so the CLI cannot merge them. It fakes
  inputs for turns the CLI started itself. A failure in our own parser quarantines a healthy agent.
  Its lifetime policy kills CLIs that would drain and exit cleanly on EOF.
- **Hand everything to the CLI and keep no host ledger.** This means writing to stdin, letting the
  CLI queue, and relying on its de-duplication. The probes show that the CLI loses unconsumed
  queued messages on a crash, and that it runs a mid-turn-merged input again after `--resume`.
  Inputs need a durable host ledger and a record-based consumed check.
- **Project turns from stdout.** stdout is lost while the host is down. A CLI-origin turn has no
  `command_lifecycle`, and one result can cover several inputs and a CLI-origin start. Only the
  record carries the turn structure durably.
- **Let the CLI decide its own lifetime (exit after each drain).** This costs a cold resume of several
  seconds on every conversational message. Restarts and upgrades still need a host-driven stop, so the host
  owns lifetime and uses EOF as its gentle tool.
- **Keep the TTL and LRU kills as they are.** A kill drops the CLI's queue and its background work.
  An EOF-based idle reclaim does neither.

## Consequences

- The host's per-agent tables split into three groups:
  - truth: `host_inbox` and receipts, the session binding, `host_provider_processes`, the
    Antigravity ledger and the stop records;
  - projection: projected turns, work steps and consumed markers;
  - legacy data: `host_turns`, `host_turn_steering` and the `harness_turn` rows. These are migrated
    expand-contract and never edited in place.
- The implementation lands in steps, each keeping production working:
  1. a shadow projector with a fixture corpus;
  2. the projection tables and a record follower;
  3. admission-free delivery for Claude;
  4. recovery by projection, together with the graceful stop and System Note protocol;
  5. removal of `harness_turn`, together with the timeline read from the record projection;
  6. the EOF lifecycle, after a probe of `ScheduleWakeup`, `CronCreate` and `Monitor` under EOF;
  7. a resident Codex;
  8. Antigravity;
  9. deletion of the old turn, steering and proof code.
- `harness_turn` admission stays until the timeline reads the projection (decided 2026-12-18,
  after step 3 landed). The host's admission cursor is the inbox id of the latest host turn
  (`latest_turn`, then the next chat after it). A CLI-started turn settled directly, without its
  inbox row passing admission, can carry a higher inbox id than a chat that was written but not
  yet claimed; the cursor would then pass that chat and it would never run. Admission through the
  inbox keeps that order correct. Re-plumbing the cursor first would build a mechanism that the
  projected timeline then deletes, so `harness_turn` goes in the same change as the timeline.
- Step 5 replaced the projection with one immutable `host_cli_turns` row per closed, input-less
  CLI turn (decided 2026-12-18). The row never passes the inbox, so it cannot move the admission
  cursor; each agent stores one monotonic `agent_timeline_row` sequence in the writer's
  transaction for every inbox row, publication event and publication-bearing CLI turn. A CLI turn
  is placed by its write-time sequence, so it follows any row already written, including a
  pending inbox row; `after_inbox_id` remains the latest host turn's inbox id for usage
  attribution and observer return values. Old `harness_turn` rows stay in `host_inbox` and are
  hidden from the timeline. A CLI turn is a top-level row with stable key
  `cli:<after_inbox_id>:<publication_id>`, an inbox row is `inbox:<inbox_id>`, and managed rows
  carry `timeline_seq` (with `publication_seq` for reply-bearing rows). One opaque `next_cursor`
  continues the page in either direction through `before`/`after`: managed cursors encode
  `seq1:<seq>`, while an attached home keeps
  `attached:<binding>:<signature>:<upper>:<native>:<mmh_seq>` with one MMH sequence stream
  beside the native record. Unread, the last message, the read bound and history seen flags use
  the same sequence; `publication_id` remains the publication identity for quotes, history and
  links. The earlier ordering tuple, publication-id read state and nested placement are gone.
- Step 8 records a turn Antigravity runs by itself the same way (`host_cli_turns`). An unproved
  turn is logged and blocks nothing; the `host_agy_background` tables, their unconfirmed count and
  its interrupt refusal, and the unused `harness_turn_stall_seconds` setting are gone.
- Existing quarantined external turns settle from the record; `meiva agents settle` and
  `meiva agents reconcile` are removed.
- The record format is an internal, unpublished CLI interface. The defence is version pinning plus
  the fixture regression, together with projection gaps that never block. Ignoring the risk is not
  an option.
- A host restart still stops running CLIs and their background work. The graceful stop makes that
  explicit, recorded and resumable. It is not avoided.
