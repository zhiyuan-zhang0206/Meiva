---
name: troubleshooting
description: "Finds out what happened to an agent, machine or service around a given time. Use for any bug, stuck or misbehaving agent, alert, or 'what happened at T' question, before reading log files by hand."
---

# Troubleshooting: what happened to X around time T

Observability is local files on each host plus the agent's own record. There is no central
log or trace store: go to the host that runs the agent and read what it wrote there.

## The path

Take the steps in order and stop when you have the cause.

1. **Find the host.** `meiva agents ls --query <id>` names the node that runs the agent.
2. **Read the conversation.** `meiva agents timeline <id>` shows what the agent was asked, what it
   said and which turns failed ([find-the-run](references/find-the-run.md)).
3. **Read the host log** on that host: `<host home>/logs/host.jsonl` (`~/.meiva/host/logs/host.jsonl`
   on a production host). One JSON object per line with `ts` (UTC), `pid`, `boot_id`, `release`,
   `level`, `logger`, `msg`, and `agent` / `inbox_id` / `trace_id` when bound. It rotates at 20 MB
   (ten rotated files, at most 14 days).

   ```bash
   jq -c 'select(.agent == "101")' ~/.meiva/host/logs/host.jsonl | tail -n 50
   jq -c 'select(.level == "ERROR" or .level == "WARNING")' ~/.meiva/host/logs/host.jsonl
   jq -c 'select(.trace_id == "<32 hex>")' ~/.meiva/host/logs/host.jsonl
   ```

   A `trace_id` joins the lines of one turn; a `boot_id` change marks a host restart.
   `Closed the harness session of agent <uuid>: <reason>` says why a CLI process was closed
   (`idle session`: nothing ran in it for the idle limit).
4. **Last: the per-process files** ([Local files](#local-files-last)) for DEBUG, a daemon that
   died before it could log, or a stack trace the host log only summarizes.

## Wrong place means a false "it did not happen"

Zero lines from one file does not mean the thing did not happen. Before concluding
"never ran / nothing lost":

- Read the host that runs the agent: another host's log says nothing about it.
- A rotated `host.jsonl.*` file may hold the window; widen the search across rotations.
- Host log `ts` is UTC; per-process files carry the machine's local time with an offset.
- `harness_exit_code` is not a failure signal (antigravity logs 1 on a normal process exit).

## Local files (last)

Go to the machine the agent lives on.

- `$MEIVA_HOME/logs/<service>.log` is the current file; Loguru rotations are
  `<service>.YYYY-MM-DD_HH-MM-SS_<pid>.log`, named for when the file **started** (a file named
  `2026-01-01_08-00-00` holds 01-01 08:00 to 01-02 08:00 local time).
- Lines carry the **machine's local time** with an offset (`+08:00`). Convert before comparing
  windows, and widen a window across a rotation boundary.
- Exec subprocess output: `$MEIVA_HOME/logs/agent-<uuid>.log`. Launchd stdout and
  stderr for the host, web server and sidecars live under `<host home>/logs/`.
- `meiva logs rotate` and `meiva logs retention` maintain these files
  (`mmhr/cli/commands/observability/docs/log-maintenance.md`).

## Deeper

| Need | Read |
|---|---|
| What was actually said: conversation content | [find-the-run](references/find-the-run.md) |
| Alerts, process, disk, connectivity, schedules, delivery | [operations](../operations/SKILL.md) |
| Cost and cluster tables | [cluster-data](../cluster-data/SKILL.md) |

Not for: computer-use traces (`/api/computer/traces`).
