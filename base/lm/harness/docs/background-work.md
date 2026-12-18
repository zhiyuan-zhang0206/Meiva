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

A Claude Code agent's CLI (`HostClaudeResident`) and a Codex agent's app-server
(`HostCodexResident`) are residents, kept across turns; `HostResidents` in
`services/agent_runner/agent_host/invocation/external/host_residents.py` closes them, with the
selection in `external/resident_policy.py`. An Antigravity agent's ACP process (`HostAgyResident`)
is kept the same way by `HostAgyResidents` (`external/host_agy_residents.py`), with the same
policy, the same in-band interrupt (`session/cancel`) and the same stop note; it also holds the
agent's provider writer (`external/host_agy_writer.py`), released once its close is confirmed.
A turn Antigravity runs by itself over a finished task or a fired timer is proved from its record
and recorded in `host_cli_turns`, like a Claude CLI's own turn. A turn the host cannot prove is
logged and stays in the record only: it blocks neither the next input nor an interrupt.

| Cause | Code |
|---|---|
| Idle TTL (`EXTERNAL_IDLE_TTL_SECONDS`, 1,800 s) for a resident in no turn whose CLI holds no work (tasks, monitors, pending timers); the close is the CLI's stdin EOF, then terminate after a grace | `evictions`, run by `HostResidents.sweep` on the host's periodic resident monitor and after a resident opens |
| The CLI shape changes (configuration, model, tools, harness switch) | `HostResidents.run` retires a resident whose identity differs; a runtime override retires the agent first |
| The agent is no longer writable here at the resident's generation (transfer, freeze) | `HostResidents.quiesce` |
| A turn ends other than completed or interrupted, or is cancelled by host shutdown after its input reached the CLI | `HostResidents.run` |
| An interrupt the CLI does not settle within `INTERRUPT_SETTLE_SECONDS` (15 s) | `HostResidents._interrupt`; the turn settles interrupted and its log line says the host closed the CLI |
| The CLI dies | the resident's reader ends on the stream's end; the next input opens a fresh CLI with `--resume` |
| Host shutdown | `HostResidents.close` from the adapter's `resident_scope` |

Stopping a turn does not close the CLI. The executor offers the stop to the adapter first
(`HostTurnExecutor.interrupt`); the resident sends Claude Code's in-band interrupt, a
`control_request` of subtype `interrupt`, and the turn settles `FAILED(INTERRUPTED)` from the
CLI's interrupted result. The process, its background Bash and its async sub-agents keep running,
and their reports still arrive as turns the CLI runs by itself, recorded in `host_cli_turns`.

Every close ends in the adapter's `close()`. The adapter reads
its CLI's stream in its own read loop for as long as the session lives, idle or not; what
no turn of ours owns can be a turn the CLI began itself (below). For Codex, unowned reports go to the sink
(`UnsolicitedOutput`) and wakes the agent as a `system:harness` inbound. Claude's background-task report
is recorded in the event stream only and never goes to the sink: the CLI answers it in a turn of its own,
which the host proves from the record and records in `host_cli_turns`
([details](../claude/docs/background-tasks.md#outliving-a-host-turn)).

## Keeping a session that holds work

Each session answers `background_work()` (read-only). A resident's eviction policy reads it as
`holds_work` (`services/agent_runner/agent_host/invocation/external/resident_policy.py`). That
inventory governs settled
resident sessions. An open foreground invocation uses its own
[stall and EOF evidence](../../../../agent/graph/docs/harness-foreground.md#halted-turns).

A Claude resident holding work is exempt from the idle TTL. There is no count cap, so
no resident is closed to make room for another; a turn the CLI began itself, or one of its
reports, counts as use and restarts the idle clock. Instead of a cap, the sweep logs each resident
CLI's memory (the resident set of its process tree) at most every `MEMORY_RECORD_SECONDS`
(600 s).

## What each adapter can see

| Adapter | Seen | Blind spot |
|---|---|---|
| Claude | background commands (a `Monitor` is one: `task_type=local_bash`) and sub-agents (`TaskStarted` / `TaskUpdated` / `TaskNotification`); `CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup` calls and results; a turn the CLI began itself and is still running | no event or echo says a timer fired: one-shot timers end by clock (a cron's due time comes from the result, else from its own expression, read in the zone the CLI process runs in (its `TZ`, else the host's local zone, handed to the session as `cron_timezone`); an expression that cannot be read keeps the seven-day bound), or earlier when a turn begins with no echo and no task notification after they came due (that turn is classified `SCHEDULED_WAKE`); a recurring cron ends at `CronDelete` or the CLI's seven-day expiry |
| Codex | `commandExecution` items (`agent`, `unifiedExecStartup`) started and not completed, only while the app-server has a descendant it did not start with; a `spawnAgent` child thread that is working, for at most `CHILD_SILENCE_SECONDS` (two hours) after its last frame ([Codex bridge](../codex/docs/codex.md#sub-agent-threads)); nothing once the app-server is gone; a turn the server began itself | the process-tree check guards against an item whose `item/completed` never arrives (the app-server does send it when a background command ends); no cron-like tool exists |
| Antigravity | successful cron-like `schedule` calls, held for one day, and detached timed `schedule` calls through their follow-up answer or the bounded reply deadline | a cron-like job's firing and cancellation are not visible; the timed reply boundary follows ACP tool, text and usage updates |

## Turns the CLI starts itself

A turn the CLI starts while the agent is idle (a fired timer, a finished background task; recorded for a
background `Bash` and an async sub-agent) is observed as `TurnStarted(origin=HARNESS)`, not relayed as an
inbound message. The host proves it from the record and publishes it as a host turn
([details](../claude/docs/background-tasks.md#outliving-a-host-turn)). The reply follows the same
visibility prefix rule as any reply.

## Records

The pending list is not persisted. A `SessionRecord` written while it was (`background`) still
carries the key; the registry accepts and ignores it on read and never writes it again.
