# Background work of an external CLI

An external agent (Claude Code, Codex, Antigravity) uses its CLI's own shell, background
tasks, timers and monitors. Meiva gives it no mechanism of its own for any of that; the
CLI's mechanisms must work under Meiva, and a mechanism that stops working because Meiva
closed the CLI is a Meiva bug
([decision](../../../../docs/decisions/agents/graph/2026-11-11-background-work-keeps-sessions.md)).

## What can be lost

The CLI process is the owner of the work. Close it and the work goes: Claude's `CronCreate`
and `ScheduleWakeup` timers live in the process (they do not survive a resume), Codex's
`unified_exec` commands die with the app-server, and Antigravity timers live in the ACP process. An interrupt
of a turn does not touch background work, but it does end the foreground commands the turn started
([what an interrupt stops](harness.md#what-an-interrupt-stops)).

## When a CLI process is closed

A Claude Code agent's CLI is its resident (`HostClaudeResident`), kept across turns;
`HostClaudeResidents` in `services/agent_runner/agent_host/invocation/external/host_claude_resident.py`
closes it, with the selection in `external/resident_policy.py`. Codex and Antigravity turns follow
their own owner paths ([host turn](host-turn.md)).

| Cause | Code |
|---|---|
| Idle TTL (`EXTERNAL_IDLE_TTL_SECONDS`, 14,400 s), skipped while the CLI holds work | `evictions`, run by `HostClaudeResidents.sweep` on the host's periodic resident monitor and after a resident opens |
| Size bound (`RESIDENT_LIMIT`, 32): idle residents first, those holding work last | same function |
| The CLI shape changes (configuration, model, tools, harness switch) | `HostClaudeResidents.run` retires a resident whose identity differs; a runtime override retires the agent first |
| The agent is no longer writable here at the resident's generation (transfer, freeze) | `HostClaudeResidents.quiesce` |
| A turn ends other than completed or interrupted, or is cancelled by host shutdown after its input reached the CLI | `HostClaudeResidents.run` |
| An interrupt the CLI does not settle within `INTERRUPT_SETTLE_SECONDS` (15 s) | `HostClaudeResidents._interrupt`; the turn settles interrupted and its log line says the host closed the CLI |
| The CLI dies | the resident's reader ends on the stream's end; the next input opens a fresh CLI with `--resume` |
| Host shutdown | `HostClaudeResidents.close` from the adapter's `resident_scope` |

Stopping a turn does not close the CLI. The executor offers the stop to the adapter first
(`HostTurnExecutor.interrupt`); the resident sends Claude Code's in-band interrupt, a
`control_request` of subtype `interrupt`, and the turn settles `FAILED(INTERRUPTED)` from the
CLI's interrupted result. The process, its background Bash and its async sub-agents keep running,
and their reports still arrive as `harness_turn` rows.

Every close ends in `HarnessSessions._close` → `HarnessBridge.close`. The adapter reads
its CLI's stream in its own read loop for as long as the session lives, idle or not; what
no turn of ours owns can be a turn the CLI began itself (below). For Codex, unowned reports go to the sink
(`UnsolicitedOutput`) and wakes the agent as a `system:harness` inbound. Claude's background-task report
is recorded in the event stream only and never goes to the sink: the CLI answers it in a turn of its own,
which the host proves from the record and publishes as a host turn
([details](../claude/docs/background-tasks.md#outliving-a-host-turn)).

## Keeping a session that holds work

Each session answers `background_work()` (read-only, structural protocol
`BackgroundWorkReporting` in `session/background.py`; the bridge forwards it). The host asks it
through `holds_background_work(runtime)`. That inventory governs settled
resident sessions. An open foreground invocation uses its own
[stall and EOF evidence](../../../../agent/graph/docs/harness-foreground.md#halted-turns).

The host applies the inventory as follows.

- a runtime holding work is exempt from the idle TTL;
- the size bound evicts idle runtimes first; only when nothing idle is left does it take a
  runtime holding work, least recently used first, and logs
  `harness_background_work_evicted` — that agent is told what was lost (below);
- `/stats` of the host reports `kept_alive_sessions`, the number of cached runtimes kept
  only for this reason.

## Cache bounds

| Setting | Default | Rationale |
|---|---:|---|
| `MEIVA_HOST_AGENT_IDLE_TTL_SECONDS` | 900 s (15 minutes) | Reclaims lightweight native runtime state on quiet runners. |
| `MEIVA_HOST_EXTERNAL_HARNESS_IDLE_TTL_SECONDS` | 14,400 s (4 hours) | Keeps external CLIs warm across normal conversation gaps, avoiding process startup and history replay on the next turn. The shared LRU size bound and background-work protection still apply. |
| `MEIVA_HOST_AGENT_CACHE_SIZE` | 32 | Bounds retained runtimes across both classes. In-flight turns can temporarily exceed the bound. |

Both TTLs accept finite, nonnegative seconds. A zero TTL makes a runtime eligible for age
eviction once its idle age is positive.

Deployments that previously set `MEIVA_HOST_AGENT_IDLE_TTL_SECONDS` for external
harnesses should explicitly set `MEIVA_HOST_EXTERNAL_HARNESS_IDLE_TTL_SECONDS`
if those harnesses need a value other than the default four hours.

## What each adapter can see

| Adapter | Seen | Blind spot |
|---|---|---|
| Claude | background commands (a `Monitor` is one: `task_type=local_bash`) and sub-agents (`TaskStarted` / `TaskUpdated` / `TaskNotification`); `CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup` calls and results; a turn the CLI began itself and is still running | no event or echo says a timer fired: one-shot timers end by clock (a cron's due time comes from the result, else from its own expression, read in the zone the CLI process runs in (its `TZ`, else the host's local zone, handed to the session as `cron_timezone`); an expression that cannot be read keeps the seven-day bound), or earlier when a turn begins with no echo and no task notification after they came due (that turn is classified `SCHEDULED_WAKE`); a recurring cron ends at `CronDelete` or the CLI's seven-day expiry |
| Codex | `commandExecution` items (`agent`, `unifiedExecStartup`) started and not completed, only while the app-server has a descendant it did not start with; a `spawnAgent` child thread that is working, for at most `CHILD_SILENCE_SECONDS` (two hours) after its last frame ([Codex bridge](../codex/docs/codex.md#sub-agent-threads)); nothing once the app-server is gone; a turn the server began itself | the process-tree check guards against an item whose `item/completed` never arrives (the app-server does send it when a background command ends); no cron-like tool exists |
| Antigravity | successful cron-like `schedule` calls, held for one day, and detached timed `schedule` calls through their follow-up answer or the bounded reply deadline | a cron-like job's firing and cancellation are not visible; the timed reply boundary follows ACP tool, text and usage updates |

## Telling the agent what was lost

The session writes its pending list to its `SessionRecord` (`background`, in the
per-(agent, harness) file) whenever the set changes. After a process is gone — a host
restart, an update, a same-harness restart, a forced eviction, an Antigravity respawn, a
switch away and back — the next session reads the list back as lost
(`take_lost_background`), and `HarnessBridge._opening_input` prepends one system note to
the first input, listing each item by its description. An Antigravity input waiting
for a timer can span an ACP process replacement. Its opening context is prepared
after the new process loads the conversation and before the prompt is written,
so it carries work lost during that wait. The bridge retries the note when the
opening input is refused and clears it on `InputInContext`. Items already expired
when they are discovered are left out. Work known to be pending when the adapter
retires a process stays reportable past its former deadline. The agent decides
whether to recreate anything. The note is the outermost
part of the opening input: it comes before the handoff (or the compaction reminder), which comes
before the input's own text, and after a restart that text can be the graph's resume note for a
reconciled input (`reconciled-resume-…`, see `delivery.md`).

## Turns the CLI starts itself

A turn the CLI starts while the agent is idle (a fired timer, a finished background task; recorded for a
background `Bash` and an async sub-agent) is observed as
`TurnStarted(origin=HARNESS)` and presented like any other turn, not relayed as an inbound message. The
event pump (`pump.py`) keeps that turn's events from its start until a subscriber has read its
`TurnStarted`, and calls the owner's `own_turn` (the host's wake for the agent). The claim finds no inbox
row but sees `bridge.has_unpresented_turn` and enters a graph run; its subscription is primed with the
turn's events so far, so the turn's text and tools reach the timeline as they would for an input's turn,
with any native task notice projected from the transcript. Antigravity supplies the notice and reply record
offsets so the graph can deliver a completed native reply even when its live reader already passed the row. A turn that
begins while a run is subscribed is read by that run and never replayed to a later one: the same turn is
presented once, however it straddles a run's start or end. The revival of a queued input of ours has its
own timeline entry (the input's). The reply follows the same visibility prefix
rule as any reply.

## Records, migration and transfer

`SessionRecord.background` is a required field. A record written before it existed is refused on
read (the same way an old single-slot record is). `backfill_record_fields` completes it with an
empty list, together with `generation`; the retired legacy cluster lifecycle CLI's converge ran it
before the runner started, and no current command does. `meiva harness verify-sessions` and `unreadable_records` report a record
missing either field as unconverged. An empty list is the true value for a record written by a process
that tracked nothing.
When an agent moves to another machine, the record travels with its pending list as it stood. The
CLI process stays behind, so on the target the list is lost work: the target's first session reads
it back and the agent is told once.
