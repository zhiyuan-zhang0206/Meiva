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

MMH keeps one resident session per active agent. An idle session that holds work through
`background_work()` remains eligible to receive autonomous turns. Idle eviction, configuration
changes, freeze, an unresponsive interrupt, a [CLI update that breaks the
session](cli-convergence.md#updates-under-a-running-session) and host shutdown use the session's
close path to reap the owned processes. An in-band interrupt leaves unrelated background work running.

MMH keeps consuming the session event stream between inputs. Autonomous turns are projected
through the same record path as input-origin turns. Their visible replies occupy the same stored
publication sequence as other Chat replies.

## What each adapter can see

| Adapter | Seen | Blind spot |
|---|---|---|
| Claude | sub-agents at every depth from their meta files; background commands (a `Monitor` is one: `task_type=local_bash`) and sub-agents (`TaskStarted` / `TaskUpdated` / `TaskNotification`); `CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup` calls and results; a turn the CLI began itself and is still running | no event or echo says a timer fired: one-shot timers end by clock (a cron's due time comes from the result, else from its own expression, read in the zone the CLI process runs in (its `TZ`, else the host's local zone, handed to the session as `cron_timezone`); an expression that cannot be read keeps the seven-day bound), or earlier when a turn begins with no echo and no task notification after they came due (that turn is classified `SCHEDULED_WAKE`); a recurring cron ends at `CronDelete` or the CLI's seven-day expiry |
| Codex | `commandExecution` items (`agent`, `unifiedExecStartup`) started and not completed, only while the app-server has a descendant it did not start with; a `spawnAgent` child thread that is working, for at most `CHILD_SILENCE_SECONDS` (two hours) after its last frame ([Codex bridge](../codex/docs/codex.md#sub-agent-threads)); nothing once the app-server is gone; a turn the server began itself | the process-tree check guards against an item whose `item/completed` never arrives (the app-server does send it when a background command ends); no cron-like tool exists |
| Antigravity | successful cron-like `schedule` calls, held for one day, and detached timed `schedule` calls through their follow-up answer or the bounded reply deadline; active `invoke_subagent` descendants (with multi-depth rollup via `GetAllCascadeTrajectories` metadata) and background `run_command` tasks | a cron-like job's firing and cancellation are not visible; the timed reply boundary follows ACP tool, text and usage updates |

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

Every entry of the background work names its starter in `parent_id` (none: the session
itself). An entry whose starter the CLI does not record hangs at the session. The Agent-facing
lists (`get_status` and the lost-work notice) hold only what the session started itself.

| Harness / Runtime | Descendant depth and coverage | Not seen |
|---|---|---|
| Meiva harness | Every depth, with each Agent's own shells and schedules | None for hosted Meiva agents |
| Antigravity | Every depth from the trajectory metadata (`GetAllCascadeTrajectories`), each with its parent, its commands and its schedules | A cron-like job's firing and cancellation |
| Claude Code | Sub-agents at every depth, from the session's sub-agent meta files | Commands, monitors and timers started by a sub-agent are not visible yet: only the main session record is read for them. A sub-agent started in the foreground is not listed (the session shows as working while it waits). A nested background sub-agent whose meta never records `finished` shows as running until the session ends |
| Codex | Direct `spawnAgent` child threads (bounded by `CHILD_SILENCE_SECONDS`) | Grandchildren, and the schedules and shells of a child thread |

## Turns the CLI starts itself

A turn the CLI starts while the agent is idle (a fired timer, a finished background task; recorded for a
background `Bash` and an async sub-agent) is observed as `TurnStarted(origin=HARNESS)`, not relayed as an
inbound message. MMH projects its durable record under the harness origin
([details](../claude/docs/background-tasks.md#outliving-a-host-turn)). The reply follows the same
visibility prefix rule as any reply.

## Records

The pending list is not persisted. A `SessionRecord` never carries the retired `background` key;
the registry refuses a record that still does, and the one final migration strips it.
