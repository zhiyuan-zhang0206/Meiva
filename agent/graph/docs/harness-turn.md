# Harness turn

The hosted external path is `AgentHost → drive_external → run_external_turn → HarnessBridge`.
AgentHost admits each wake with the current placement and runtime write lease, then owns
control and turn settlement. The provider bridge owns the CLI process and a single event
pump, including events that start a Host wake with an empty inbox. Native graph and saver
construction happens at the first Native turn.

The shared foreground loop and read notifications live under `agent/runtime/external/`.
External harnesses never enter the native LangGraph graph (`agent/graph/`). The hosted
external path uses the durable inbox and provider records for recovery. Existing historical
graph checkpoints remain readable through historical readers.

## Turn boundaries

A wake enters the external driver when the head of the inbox is deliverable, a previous
handoff needs reconciliation, or the bridge observed a provider-initiated parent turn.
Restart uses the shared lifecycle owner, with the exact claimed row and
incarnation. Fork markers stay in the inbox until the provider confirms
delivery. Unsupported compaction control is consumed at the inbox boundary.

The driver uses graph-free handoff and prompt assembly. The External plugin registry is
selected before loading faces. Preparation records share the original input key, and the
provider's in-context event commits the corresponding hook delta with the row settlement
when the forward marker is present.

## External runtime timeline

The host indexes confirmed source rows in the agent's V2 runtime stream. The
CLI's record remains the source of event bodies. While a turn runs, parent
adapter events supply live timeline drafts until confirmed rows replace them.
`ReadTimelineSink` coalesces record notices and lets the foreground steer or
interrupt the turn while the sink waits for the closing row. At turn end the
consumer drains its queue within a bounded window before terminal events are
sent. When the Claude Code drain times out, the host retires the CLI so the
next invocation has a fresh turn opening. The process and its event pump can
be discarded because record recovery seals the original transcript from its
durable cut on admission, including complete rows the live projection missed.
Retirement also ends work still running inside that CLI.

- The foreground folds adapter events into `TurnProtocol` for abort handling, input handback,
  wake polarity and reply correction. It commits inbox settlements before notifying the live sink.
  A normal completion with activity or reply text must have a live-readable adapter record. The
  foreground checks for that file within the record's close window independently of projecting
  rows. A missing or unsupported record reports a setup failure naming the session and location.
  An interrupted or faulted turn keeps its original disposition while the sink flushes the view.
- An input is settled by the stream's acknowledgement (`InputInContext`) or by reading the record after a failure, and
  `commit_handed` settles the same claimed attempt in both cases. In Timeline
  V2 the earlier dispatch transaction indexes the original inbox body. Its
  `inbound_id` connects the pending message and the ordinary timeline row.
  The provider record still supplies independent delivery and turn evidence.
- The reply to the user is delivered from the projected items, once each, under the harness record's stable key
  (`capture_keyed_items`). For a forked Claude Code agent whose cloned `.jsonl` carries the parent's history (with copied `user` rows stamped with the child's first `promptId`), `ReadTimelineSink` anchors and persists a per-session fork delivery floor (`<agent_id>.<harness>.floor`) at the start of the child's own rows so pre-fork parent replies stay readable on the timeline without ever publishing into `agent_publications`. The reply-visibility check of a finished reply, and with it the correction input, is made on the
  `AssistantText` event or the terminal reply text if no reply event arrived.
- Usage is logged from the turn's result frame (`log_turn_usage`); the sub-agents' tokens are in
  that figure only as the CLI reports them. The host gives External turns their own receipt
  staging callback. The Native checkpoint receipt eligibility check runs only for a Native turn
  with a write lease.
- The CLI finds its login through `USER` and `LOGNAME` besides `HOME`; the session's child environment carries all three
  (`HOST_PASSTHROUGH_KEYS` in `base/host/env/agent_env.py`), and the record is under that `HOME`
  (`<home>/.claude/projects/<workspace slug>/<session id>.jsonl` for Claude Code).

Codex and Antigravity use the same record-read path ([the plan](../../../future/agent/transcript-timeline-source.md)).

## The bridge

`bridge.py` holds one adapter session per runtime (`AgentRuntime.harness_bridge`),
closing on eviction, `drop_agent` or host shutdown. Resumed sessions reuse the id
in `FileSessionRegistry`.

- `bridge_for` builds the handoff and gives each adapter the registry, which
  keeps one record per harness. The handoff is co-delivered once on the
  first turn of a fresh session; `HarnessBridge` tracks delivery per active session
  so later `set_handoff` calls on a warm or resumed session never re-prepend the
  handoff document. `_build_grounded_handoff` also saves the document to
  `meiva_instructions.md` in the agent's workspace and ends the message with a pointer
  to it (see [the handoff document](../../../base/lm/harness/docs/handoff.md)); after
  a compaction the bridge puts a short reminder in front of the next turn's input.
- The launch handoff includes [harness-specific conduct](system-prompt/framework-sections.md).
  Codex gets guidance on owning the user’s goal and communicating decisions. Antigravity
  receives evidence calibration when its configured catalog model is Gemini.
- `deliver(inputs)` ensures the session, puts the handoff (first input of a fresh session) or the
  compaction reminder (first input after the CLI compacted) in front of the first input, and hands the
  batch over; `subscribe()` returns the session's events from now on, so a caller subscribes first. The
  bridge never waits for a turn: the hosted driver reads events and decides. Inbound text omits per-turn visibility
  injection; a reply that breaks the contract triggers a correction input inside the same invocation.
- A session that faults or closes mid-turn retires itself and raises a fatal stream
  abort; the next inbound opens a fresh resumed session from the registry. Only a
  failure that names this turn ends it, and a session failure ends it as a closed
  session rather than as this turn's verdict
  ([attribution](../../../base/lm/harness/docs/attribution.md)).
- A non-empty notice a harness reports after its turn becomes a
  `system:harness` inbound (`base/agents/inbox/harness_notice.py`), so
  the agent wakes on it through this same path.
- Retirement is asynchronous (`HarnessSessions.retire`), and the next turn awaits
  `join` before starting a replacement CLI. Cancelling a waiter does not cancel the
  close. Observed process residue raises after the settle window, and that fence is
  re-checked on every later join: it refuses while one of the residue pids is alive
  and lifts (`harness_close_residue_gone`) once none is. Any other close error stays
  fenced across later joins. Each refusal is a fresh `HarnessCloseFenceError` caused
  by the stored error. An unobserved process tree logs `harness_close_unobserved`.
- Missing SDKs or refused submissions raise `HarnessSetupError` and settle on the
  same fatal-stream path.
- A foreground interrupt calls `interrupt` via `subscribe_interrupt` and logs the
  adapter's `settled` report verbatim (`None` stays unobservable). It reads the
  terminal result on the same session so background work remains owned there.

Configuration updates and service shutdown use the same durable restart path as
Meiva turns: an interrupted harness turn keeps the restart cause, then claim and
ownership release settle it before continuation. An idle agent gains no automatic
continuation. The shared deadlines and shutdown fallback are owned by
[Agent-host graceful exit](../../../services/agent_runner/agent_host/lifecycle/docs/graceful-exit.md).

An explicit external harness restart or a harness switch delivers its restart
message as a lifecycle system note on the selected harness. A harness switch writes nothing to
the outgoing history, whether that is the native checkpoint or an external CLI record: the switch is
shown by the agent's [harness epochs](../../../base/agents/epochs/docs/epochs.md), closed and
opened in the transaction that stores the new harness.

## Cost and usage

Each non-replayed terminal result with observed usage logs the same `llm_usage` row the built-in loop logs, with
`usage_kind="agent"` and `source` set to the harness name, so the two runtimes
stay comparable in one place. A turn whose provider reported no tokens logs
nothing.

Accounting never decides whether a reply survives: the turn has finished by the
time its row is written, so usage a price book refuses — a provider reporting
cache reads outside the prompt, a model missing from the catalog — logs
`harness_usage_log_failed` and leaves the reply in the window. The gap belongs in
the log, not in answers the user already paid for.

Execution model/effort resolve through the registry binding described in
[Harness execution models](../../../base/agents/docs/harness/harness-models.md).

## Capability boundary

Native-only context/lifecycle operations (`fork`, `compact`, `meiva.self.attach`)
versus supported external-harness `meiva.self` (including `restart`, applied at the turn
boundary) and API restart surfaces are defined in
[Harness turn capability boundary](harness-capability-boundary.md).
