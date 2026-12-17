# Provider harness

`base/lm/harness/` is what every external agent runtime shares with the host.
An adapter (Claude Agent SDK, Codex app-server, Antigravity CLI) owns the transport
and the message mapping; this package owns everything whose meaning
does not change when the provider does, so a second adapter adds a directory
instead of a second vocabulary.

The adapters implement one contract — `connect(resume)` / `send(text)` /
`interrupt()` / `stream()` / `close()` — and are expected to preserve nine
invariants the host relies on:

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
7. the handoff is injected once, when the session is created, and never again on
   resume; when a bound session id is supplied (`resume` is non-`None` or loaded from
   the registry), a failed resume fails fast instead of silently
   falling back to a fresh session;
8. a faulted or closed session stops being usable: the bridge retires it instead of
   delivering to it again;
9. `close()` returns only after the session's process tree is gone, or raises
   `CloseResidueError` when the adapter's settle window still observes residue; the
   error names the pids and can be asked again whether any still runs. An unobservable
   tree remains explicitly unknown; it is not proof that every descendant exited.

## What an interrupt stops

`interrupt()` means "stop the current turn's work", as a native agent's cancel does: a command the turn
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
| `cancel.py` | `CancelReport`, `ProcessObservation`, `describe`, `Sweep`, and the pure functions that cut a report from them |
| `events.py` | `BridgeEvent` and its members, plus the droppable (text delta) versus control split. A delta's optional `block` is the adapter's stable id of the output block (Claude `<message.id>:<block index>`, Codex the item id, `None` where the CLI gives none): the live overlay's block identity and, when the record carries the same id, the exact key that retires it |
| `turn.py` | `SessionTotals`, `add_cost` |
| `engine.py` | `HarnessSession` (the adapter contract), `TurnEngine` (what a graph run needs), and `HarnessTurn` (one turn's reply, usage and boundary) |
| `handoff.py` | the sectioned handoff document, `HANDOFF_VERSION`, its rendered byte size, and the workspace file it is saved to for after a compaction |
| `registry.py` | `SessionRecord` and `FileSessionRegistry`: one JSON document per (agent id, harness), atomic replace; `migrate_single_slot_records` converts the older one-document-per-agent layout; the source of a fork's session to clone ([fork](fork.md)) |
| `registration.py` | `HarnessRegistration` and `RegistrationStore`: the attachment row the bridge writes, always with an expiry, plus the crash sweep |
| `process.py` | `ChildProbe`, the psutil implementation, tree snapshots, Linux `oom_score_adj` isolation (`apply_process_oom_score_adj`) and the bounded wait for a pid to disappear |

`process.py` stays provider-neutral on purpose: "is anything still running under
this pid?" is the same question for every adapter; only how an adapter learns its
root pid differs. `client_pid()` is the one best-effort helper: it reads an SDK
client's private transport, returning `None` rather than guessing. That debt is
registered in the [tech-debt ledger](../../../../future/tech-debt/ledger.md).

## CLI delivery and convergence

Session environment construction (`wiring.session_environ`), `PATH` rebuilding
(`with_harness_path`), `MEIVA_PYTHON` interpreter delivery, and per-adapter binary
resolution (`resolve_harness_binary`) are defined in
[Harness CLI and environment delivery](cli-delivery.md).
Path resolution, discovery, catalog pinning, host convergence steps, and runner update schedules are described in
[External harness CLI convergence and delivery](cli-convergence.md).

## Unanswered questions after the CLI compacted

An external CLI compacts its own context, so there is no moment before it that the platform can use; only the `ContextCompacted` event is known. The next input then carries, with the reminder to re-read the saved instructions, a list of the agent's unanswered questions read from `agent_questions` (`HarnessBridge.deliver(inputs, compaction_note=...)`, composed by the harness turn). It follows the opening-input rule: it counts as delivered only when that input is in the model's context (`InputInContext`), and a refused or lost input is handed over again with it. An agent with none gets no text. The first handoff of a new or resumed session does not list questions. A Meiva compaction of an external harness agent (a request or `meiva.self.compact`) is a different path: `init_context` carries the summary in the reset input, and the same list follows the summary there. The pre-compaction reminder is native-only (the hook returns for any external harness), so an external harness agent has no pre-compaction list.

## The handoff document

The handoff is a wire format, not an internal dataclass: the waking agent reads
it as the first message of a fresh session, and its rendered size is a per-wake
cost the host reports (`Handoff.size_bytes()`).
Section order, the versioned field set and the tests that pin both are defined in
[The handoff document](handoff.md).

## Context kept current in a running session

A feature can contribute `refreshes` (`HarnessContribution.refreshes`): pieces of context read
fresh before each turn, each a `ContextRefresh` with a key, a full `body` and a one-line `notice`.
A conversation is given each body once. A fresh session gets it inside the handoff. A resumed
session whose record names no digest for the key (a record from before the field existed) or a
fork (its clone is a new record) gets the body on its next turn. After that, a changed body is told
by its notice alone, so the CLI's append-only transcript does not collect one copy per edit.
What was given is `SessionRecord.context_digests` (key → digest of the body last made known),
written through the session when the input that carried it is in the model's context; a refused
or lost input carries it again. A session that does not keep digests (`ContextDigestKeeping`) is
given no refreshes. The memory feature uses this for the shared index, the personal index and
`INHERIT.md`.

## Who a message belongs to

The failure split, the `_claim` entry point and where unowned output goes:
[attribution](attribution.md).

## Input delivery and acknowledgements

One `deliver()` operation, two acknowledgements, observed turns and reconciliation:
[delivery](delivery.md).

## Identity

Session registry persistence, attachment claims and harness matching are defined in
[Harness session identity](session-identity.md).

## How a session ends

`close()` waits for the CLI child (and its tree) and then answers `exit_code`, in the
same three states the agent row carries: `None` while the child is running or was
never observable, `0` for a normal exit, non-zero for an abnormal one. The bridge
re-exposes it as `TurnEngine.exit_code` for the host that retires the session, and
only a close that finished is recorded — an agent on the built-in loop has no child
at all and stays `NULL` rather than record a fake `0` (task #5616).

## Testing

`base/lm/harness/tests/` covers the shared half alone — the handoff render and
its pinned field set, the registry's atomicity and refusal cases — with no
provider dependency, which is the point of the split.

## Parent context and sub-agents

The timeline shows the parent session's input, thinking, top-level tools and results, replies,
and system messages delivered to the parent. Providers use child lifecycle signals to track
background work and discard child text and tools before they reach the parent stream. See
[parent context and sub-agents](subagent-text.md).

## Background work and the idle cache

A session that holds background work (a CLI background command, sub-agent, timer or cron
job) is not idle: the host's idle TTL skips it and the LRU bound takes it last, and a CLI
process that is closed anyway leaves a note for the agent about what was lost. The
adapters answer `background_work()`; the bridge prepends the lost-work note in
`_opening_input`. See [background work](background-work.md).

## Linux OOM isolation

Under `meiva-root`, `agent_host.daemon` runs inside one memory-capped systemd user scope
(`MEIVA_AGENT_HOST_MEMORY_MAX_MB`, `Delegate=no`, `OOMPolicy=continue`). Spawning a nested
`systemd-run --user --scope` from inside that scope would place the child in a sibling scope under
`app.slice`, escaping the aggregate host memory cap. Instead, each external harness adapter
(`AcpTransport`, `StdioAppServer`, `ClaudeSession`) raises its spawned process tree's
`/proc/<pid>/oom_score_adj` right after launch via `apply_process_oom_score_adj` (avoiding
`preexec_fn` in the multithreaded daemon): `agent_host.daemon` stays at `0`, user-visible harness
sessions default to `MEIVA_HARNESS_OOM_SCORE_ADJ` (`500`), and hidden background workers default
to `MEIVA_HARNESS_HIDDEN_OOM_SCORE_ADJ` (`800`, matching native `MEIVA_EXEC_OOM_SCORE_ADJ`). All
descendants forked by the CLI inherit the score atomically on Linux; hosts without procfs (macOS)
skip the adjustment without error.
