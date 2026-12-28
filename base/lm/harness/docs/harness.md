# Provider harness

The [Agent Runtime Protocol (ARP)](../../../api_contracts/harness/arp/events.py)
carries commands and events between [Meiva Multi-Harness Runtime (MMHR)](../../../../docs/conventions/architecture/vocabulary.md#agent-stack-and-deployment)
and all four harnesses. Meiva Harness reads and writes ARP over JSONL. The
Claude Code, Codex, and Antigravity adapters translate at their native CLI
boundaries and publish the same event types directly. Temporary drafts and
tool activity feed the live view. Durable checkpoint and provider transcript
evidence feed the Host turn projection.

The adapters implement one contract, `protocol.HarnessSession`: `start(resume)` /
`close()` / `events()` / `deliver()` / `steer()` / `interrupt()` / `compact()` /
`context_usage()` and `background_work()`. They are expected to preserve ten invariants the
host relies on:

1. an input is handed over with `deliver()` and reported only by events; the session
   keeps no queue, and the caller decides what to hand over next;
2. an input's key is the caller's own and is echoed by every event about it; a
   repeated key is a re-delivery that reaches the harness, never a replayed answer;
3. nothing is buffered beyond the bounded event queue;
4. a hosted `interrupt()` targets the running turn, whoever began it, and preserves the
   session. A matching provider terminal result confirms cancellation. Process
   observations report cleanup separately. Providers without a foreground-only
   control leave the turn running and report that cancellation is unavailable;
5. turns can run for as long as the provider needs, including while it is quiet.
   Setup, transport, cancellation and shutdown keep their own bounds;
   `CancelReport.settled` means the turn's foreground work has stopped (below);
   its sole consumer is the `harness_interrupt` log line, and nothing (restart, reclaim, retry) reads it;
6. usage and cost accumulate per turn, and `Usage.input_tokens` is the whole
   prompt — cache reads and cache writes included, with those two fields as
   subsets — whatever shape the provider reports them in;
7. when a bound session id is supplied (`resume` is non-`None` or loaded from
   the registry), a failed resume fails fast instead of silently
   falling back to a fresh session;
8. a faulted or closed session stops being usable: the host retires it instead of
   delivering to it again;
9. `close()` tears down the session's process tree. `close_isolated` records the outcome; an
   unobservable tree remains explicitly unknown, not proof that every descendant exited.
10. `compact()` asks the CLI to compact its own context through the provider's own
    channel. It returns only after the CLI confirms the compaction and the session has
    emitted `ContextCompacted`; while a turn is active it raises `CompactWhileRunningError`
    immediately without queueing, and Claude also treats an unsettled input or a pending
    background-task answer as busy. A rejection, failure, missing compaction or CLI exit
    raises `HarnessCompactError`. Neither error is an event; the compact's own result never
    settles, opens or bills a harness turn. `context_usage()` returns the last
    `ContextUsage` reading the CLI reported, and the event names the whole prompt's used
    tokens (cache included) and the model window when the CLI names it.

## What an interrupt stops

`interrupt()` means "stop the current turn's work", as a Meiva Harness agent's cancel does: a command the turn
started in the foreground does not keep running after it. Two things are not the turn's work and the
interrupt leaves them alone, neither signalling nor waiting for them: the CLI's own helpers (MCP servers,
the Codex code-mode host, however late the CLI starts them) and background work that is meant to outlive
the turn ([background work](background-work.md)). `CancelReport.settled` says the same in all three
adapters: the foreground work is gone (`None` when the tree cannot be observed, `False` with the survivors
in `remaining` when it is not).

What counts as the turn's foreground work is read off the process tree, by the structure the two CLIs
share and not by command line (the probe keeps 200 characters, and each CLI wraps the command its own way):
`ChildProbe.tool_processes` returns the members of a session led by a direct child of the CLI that is not
the CLI's own session. Both CLIs start a tool call's command that way (Claude Code as
`/bin/zsh -c source …/shell-snapshots/… eval …`, Codex as the command itself), and what the command starts
without detaching stays in its session; MCP servers and the Codex code-mode host stay in the CLI's own
session, and a worker a helper detaches sits below the helper, not directly under the CLI. The turn's
foreground work is the tool processes that appeared since the turn began (`foreground_work`; a background
command of an earlier turn is already in the baseline).

| Adapter | Foreground work on interrupt |
|---|---|
| Claude Code | the CLI ends it; the adapter waits for it to be gone. A background command (`run_in_background`) the CLI announced with `TaskStarted` is claimed when announced and left out |
| Codex | the adapter ends it: SIGTERM, then SIGKILL after `cancel_settle_seconds`; `killed` names what needed SIGKILL. The protocol has no request for it: `command/exec/terminate` answers only for a `command/exec` the client started, and a `commandExecution` item's `processId` is the app-server's own id, not an OS pid (observed on 0.166). A command the turn started and yielded while the turn still ran cannot be told from a foreground one (the item stays `inProgress` either way), so an interrupt ends it; only a command left over from an earlier turn is background |
| Antigravity | the CLI receives `session/cancel` and stays alive. The adapter reports whether observed foreground tools settle |

Adapters: [Claude harness adapter](../claude/docs/claude.md), [Codex app-server session bridge](../codex/docs/codex.md),
[Antigravity (agy) session bridge](../antigravity/docs/antigravity.md). Contract, provider differences
and open questions are recorded in
[external harness adapters](../../../../docs/decisions/agents/graph/2026-10-19-external-harness.md).

## Modules

| Module | Owns |
|---|---|
| `base_session.py` | `BaseHarnessSession`, `ActiveTurn` and `SessionBinding`: the shared session state (the turn an input of ours started in an idle session, the delivery ledger, bounded event queue with delta dropping, background `TaskGroup` management, `SessionRegistry` persistence, injected `Clock`). There is no queue and no outcome: a turn is reported only by its events, and what to deliver next is the caller's decision |
| `protocol.py` | `HarnessSession`, the Protocol every adapter session implements: session lifecycle, event stream, delivery/steering, interrupt, on-demand compaction and the last context-usage reading |
| `cancel.py` | `CancelReport`, `ProcessObservation`, `describe`, `Sweep`, and the pure functions that cut a report from them |
| [ARP events](../../../api_contracts/harness/arp/events.py) | `ArpEvent` and its members, plus the droppable (text delta) versus control split. A delta's optional `block` is the adapter's stable id of the output block (Claude `<message.id>:<block index>`, Codex the item id, `None` where the CLI gives none): the live overlay's block identity and, when the record carries the same id, the exact key that retires it |
| `turn.py` | `SessionTotals`, `add_cost` |
| `engine.py` | `HarnessTurn` (one turn's reply, usage and boundary) |
| `registry.py` | `SessionRecord` and `FileSessionRegistry`: one JSON document per (agent id, harness), atomic replace; refuses the older one-document-per-agent layout |
| `process.py` | `ChildProbe`, the psutil implementation, tree snapshots, Linux `oom_score_adj` isolation (`apply_process_oom_score_adj`) and the bounded wait for a pid to disappear |

`process.py` stays provider-neutral on purpose: "is anything still running under
this pid?" is the same question for every adapter; each adapter transport owns
its child subprocess directly and exposes public `.pid` and `.returncode`
properties.

## CLI delivery and convergence

`PATH` rebuilding
(`harness_child_path`), `MEIVA_PYTHON` interpreter delivery, and per-adapter binary
resolution (`resolve_harness_binary`) are defined in
[Harness CLI and environment delivery](cli-delivery.md).
Path resolution, discovery, unpinned catalog specs, and upgrade-only update schedules are described in
[External harness CLI convergence and delivery](cli-convergence.md).

## Who a message belongs to

The failure split, the `_claim` entry point and where unowned output goes:
[attribution](attribution.md).

## Input delivery and acknowledgements

One `deliver()` operation, two acknowledgements, observed turns and crash recovery:
[delivery](delivery.md).

## Identity

Session registry persistence, attachment claims and harness matching are defined in
[Harness session identity](session-identity.md).

## How a session ends

`close()` waits for the CLI child (and its tree) and then answers `exit_code`, in the
same three states the agent row carries: `None` while the child is running or was
never observable, `0` for a normal exit, non-zero for an abnormal one. The host that
retires the session reads it, and
only a close that finished is recorded — an agent on the built-in loop has no child
at all and stays `NULL` rather than record a fake `0`.

## Testing

`base/lm/harness/tests/` covers the shared half alone — the registry's atomicity and refusal cases — with no
provider dependency, which is the point of the split.

## Parent context and sub-agents

The timeline shows the parent session's input, thinking, top-level tools and results, replies,
and system messages delivered to the parent. Providers use child lifecycle signals to track
background work and discard child text and tools before they reach the parent stream. See
[parent context and sub-agents](subagent-text.md).

## Background work and the idle cache

A session that holds background work (a CLI background command, sub-agent, timer or cron
job) is not idle: the host's idle TTL skips it and the LRU bound takes it last, and a CLI
process that is closed anyway records what was lost. The adapters answer
`background_work()`. See [background work](background-work.md).

## Compaction and context usage

Every adapter exposes the same two operations on its session.

| Adapter | `compact()` asks for | `ContextUsage` comes from |
|---|---|---|
| Claude Code | a stream-json user message whose text is `/compact`; leaving `client_composed` unset ensures the CLI dispatches the slash command | each assistant message's usage (`input_tokens` plus cache read/write), with `window_tokens` from the result's `model_usage.contextWindow` |
| Codex | `thread/compact/start {threadId}`; completion is the `contextCompaction` item | `thread/tokenUsage/updated`: `tokenUsage.last.totalTokens` and `modelContextWindow` (nullable) |
| Antigravity | an ACP `session/prompt` with text `/compact` | ACP `usage_update`: `used` and `size` |

`ContextCompacted` is the completion signal in all three. Claude maps the
`compact_boundary` system message, Codex maps the completed `contextCompaction` item and
Antigravity watches its transcript for a completed `CHECKPOINT` row (historical
checkpoints present before the session starts are not replayed, and a checkpoint identity
seen before a truncation or replacement is not reported again when the prefix regrows).
`ContextUsage` is emitted
whenever the provider reports a new reading; `session.context_usage()` returns the last
one. Codex's `thread/compact/start` is verified in the 0.166.0 app-server schema and
Antigravity dispatches `/compact` over ACP; its session startup gate (`agy` 1.6.2 or
later) is the only version check.

`HarnessCompactError` and its `CompactWhileRunningError` subclass are exported from
`base.lm.harness`. Each adapter waits for both its CLI confirmation and its
`ContextCompacted` emission, in either order, and attributes the compaction itself to the
pending operation: Claude routes the slash-command `ResultMessage` (a background-origin
result is not the compact result, and an input turn opening fails the pending compaction),
Codex attributes the compaction turn and `contextCompaction` item, and Antigravity awaits
the registered ACP request result. Because Claude and Antigravity deliver the two facts
over independent channels, a successful confirmation waits up to `compact_boundary_seconds`
(default 5 s) for the boundary or checkpoint before raising `HarnessCompactError`; a
stream end or close fails the compaction immediately. Antigravity reports a failure while
waiting for background work, reopening, retiring or flushing during compaction as
`HarnessCompactError` as well, except for a session that was already closed or not started.

The host records the last reading per Agent and serves it in the live roster
snapshot's `context_usage` field for the Inspector meter; the user `/compact`
composer command defers a resident's compact until idle and runs `compact()` on the
resident session. See
[host turns](host-turn.md#user-compact-and-the-context-meter).

## Linux OOM isolation

An external harness adapter (`AcpTransport`, the Codex transport, `ClaudeSession`) can raise its spawned process
tree's `/proc/<pid>/oom_score_adj` right after launch with `apply_process_oom_score_adj`, from the
session config's `oom_score_adj` (unset by default), avoiding `preexec_fn` in a multithreaded
parent. All descendants forked by the CLI inherit the score atomically on Linux; hosts without
procfs (macOS) skip the adjustment without error.
