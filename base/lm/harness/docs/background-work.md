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
ends the foreground commands the turn started. In agy 1.6.5 it can also end
an older detached command ([what an interrupt stops](harness.md#what-an-interrupt-stops)).

## When a CLI process is closed

MMHR keeps one resident session per active agent. An idle session that holds work through
`background_work()` remains eligible to receive autonomous turns. Idle eviction, configuration
changes, freeze, an unresponsive interrupt, a [CLI update that breaks the
session](cli-convergence.md#updates-under-a-running-session) and host shutdown use the session's
close path to reap the owned processes. The provider owns in-band cancellation.

The idle limit is 30 minutes. `harness_keep_open` in
[`host.json`](../../../../docs/conventions/data/host-state-placement.md) lets a host keep a number of
sessions of a harness open past it
([why](../../../../docs/decisions/agents/graph/2027-01-02-keep-idle-sessions-open.md)). Every open
session of that harness counts, also one that runs a turn or holds work. Beyond the number, the
idle sessions past the limit close, the longest unused first. The host looks again when a session
opens and at least once a minute while an expired one stays open. All other reasons to close a
session apply as before. Each close writes its reason to the host log.

Adapters report confirmed items and observation gaps separately. `BackgroundWork.unverified`
keeps an idle session resident while its CLI may hold work. The activity and lost-work lists
use the confirmed items, so a gap alone neither appears as active work nor generates a
lost-work notice on explicit close.

MMHR keeps consuming the session event stream between inputs. Autonomous turns are projected
through the same record path as input-origin turns. Their visible replies occupy the same stored
publication sequence as other Chat replies.

## What each adapter can see

| Adapter | Seen | Blind spot |
|---|---|---|
| Claude | sub-agents at every depth from their meta files; background commands (a `Monitor` is one: `task_type=local_bash`) and sub-agents (`TaskStarted` / `TaskUpdated` / `TaskNotification`); `CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup` calls and results; a turn the CLI began itself and is still running | an idle task notification opens a 120-second unverified wait for a native answer. No event or echo says a timer fired: one-shot timers end by clock (a cron's due time comes from the result, else from its own expression, read in the zone the CLI process runs in (its `TZ`, else the host's local zone, handed to the session as `cron_timezone`); an expression that cannot be read keeps the 30-day bound), or earlier when a turn begins with no echo and no task notification after they came due (that turn is classified `SCHEDULED_WAKE`); a recurring cron ends at `CronDelete` or the CLI's 30-day expiry |
| Codex | `commandExecution` items (`agent`, `unifiedExecStartup`) started and not completed, only while the app-server has a descendant it did not start with; a child thread (`subAgentActivity` or `spawnAgent`) that is working, for at most `CHILD_SILENCE_SECONDS` (two hours) after its last frame ([Codex bridge](../codex/docs/codex.md#sub-agent-threads)); nothing once the app-server is gone; a turn the server began itself | an open command keeps work unverified when its PID or process tree cannot be observed. The native completion still clears it. Codex has no cron-like tool |
| Antigravity | Timers, background commands and active descendants from the [Connect task snapshot](../antigravity/docs/antigravity.md#task-activity-and-write-admission) | Missing or incomplete observations keep activity unverified until Connect can resolve it |

## Working vs. active and observability boundaries

See the [canonical liveness and descendant vocabulary](../../../../docs/conventions/architecture/vocabulary.md#agent-liveness-and-descendant-vocabulary)
for definitions. At the harness boundary, provider-raw sub-agent tools and events
(Antigravity `invoke_subagent`, Claude Code `Agent` tool, Codex `spawnAgent`) map into
Meiva's **`descendant`** concept.

- **`working`** is strictly foreground execution on this node itself (streaming LLM output,
  streaming a tool call, or executing a foreground tool call). Held schedules, background
  commands/tasks, and active descendants never make a node `working`.
- **`active`** is the transitive fixed-point across all owned work and all descendants at
  any depth (`working(a) OR schedules(a) > 0 OR shells(a) > 0 OR background(a) OR exists d in
  descendants(a): active(d)`). Holding any background item listed above keeps a node
  `active` (and out of idle TTL eviction) even when it is not `working`.
- **`idle`** requires `reachable(a) AND NOT active(a)`. Unreachable sessions report
  `unavailable`, never `idle`.

### Observability boundaries

The Host and Bridge report a timer's known fire time as `scheduled_at` and its
observation deadline as `until`. The roster keeps both deadlines to refresh
the view. Only the former is a launch time. A recurring Claude Code job also
carries its cron expression and the available scheduling timezone.

Every entry of the background work names its starter in `parent_id` (none: the session
itself). An entry whose starter the CLI does not record hangs at the session. The Agent-facing
lists (`get_status` and the lost-work notice) hold only what the session started itself.

| Harness / Runtime | Descendant depth and coverage | Not seen |
|---|---|---|
| Meiva harness | Every depth, with each Agent's own shells and schedules | None for hosted Meiva agents |
| Antigravity | Every depth from Connect summary parent metadata, with commands and schedules from native steps | Task details omitted by the provider |
| Claude Code (Bridge) | Sub-agents at every depth, started in the foreground or the background, from their meta files and their own records; each one's background commands, monitors and timers | See below |
| Codex | Child threads at every depth; over a Bridge also the background commands of a child thread | A child's timers (Codex has none). A child that sends no frame for `CHILD_SILENCE_SECONDS` is taken as finished. A Host-run Codex session lists child threads but not their commands |

### How a Claude Code sub-agent ends

A sub-agent of a Bridge's Claude Code session runs until one of these holds:

- its meta file records `finished` or `stoppedByUser`;
- its parent's record, or any other record of the session, reports it ended (a task notification,
  `TaskStop`, or for a foreground one the result of the call that started it), and its own record
  has no newer row;
- its own record ends with a finished answer or an interrupt;
- it was started in the foreground and its parent no longer runs, or got a new prompt;
- its record has been silent since before the oldest owning process began.

An ended sub-agent stays listed, not working, while something it started still runs.

Known limits, from replaying real session records:

- A background sub-agent whose process died without writing any end shows as working while another
  process holds the session and its last row is newer than that process.
- A notice or result written between two rows of a sub-agent that goes on shows it ended until its
  next row.
- The sub-agent records are read after the timeline and the inbox, in bounded steps, and none of
  their work is listed until all were read once. That takes seconds for a session with hundreds of
  MB of them; later refreshes read only what was appended.

## Turns the CLI starts itself

A turn the CLI starts while the agent is idle (a fired timer, a finished background task; recorded for a
background `Bash` and an async sub-agent) is observed as `TurnStarted(origin=HARNESS)`, not relayed as an
inbound message. MMHR projects its durable record under the harness origin
([details](../claude/docs/background-tasks.md#outliving-a-host-turn)). The reply follows the same
visibility prefix rule as any reply.

## Records

The pending list is not persisted. A `SessionRecord` never carries the retired `background` key;
the registry refuses a record that still does, and the one final migration strips it.
