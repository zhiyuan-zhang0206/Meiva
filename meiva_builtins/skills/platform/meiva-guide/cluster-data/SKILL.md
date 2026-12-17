---
name: cluster-data
description: "Reads Meiva cluster data such as audit events, telemetry, inboxes, tasks, schedules and costs. Use when an agent needs facts about the cluster that no meiva.* call returns."
---

# Reading cluster data

Each node keeps its records in SQLite under `~/.meiva/host/state/`: `host.db` (host-wide
tables) and `agents/<uuid>/agent.db` (one per agent). Most questions have a supported
entry that returns a typed value and keeps working when the schema changes. Use an entry
first and fall back to a direct SQLite query only when none fits.

## 1. Use a supported entry first

| You want | Use |
|---|---|
| Your own identity | `meiva.self.AGENT_ID` |
| Which agents exist, their status and machine | `meiva.agents` (`meiva.help(meiva.agents)`), or `meiva agents ls [--query Q] [--limit N]` |
| One agent's node, harness and generation | `meiva agents ls --query <agent_id>` |
| What an agent has been doing | `meiva agents timeline <agent_id> [--limit N] [--after-id ID]` |
| Schedules and their runs | `meiva schedules ls`, `meiva schedules get <name>`, `meiva schedules runs <name> [--limit N]`, `meiva schedules logs <name> [--lines N]` |
| Open questions waiting for the user | `meiva agents questions <agent_id>` |
| Files of an agent, delivering something to the user | `meiva.files`, `meiva.ui` |

`meiva <command> --help` owns the exact flags. When the table has a row for your
question, stop there.

## 2. Query SQLite directly

Searching message text across agents, cost split per model and day, and the scheduler's
bookkeeping have no entry. Events, logs, spans and metrics are not a SQL job
([troubleshooting](../troubleshooting/SKILL.md)); the databases keep only the persisted
subset, so a query there can wrongly show "did not happen". Each node holds only its own
host's agents; query other nodes on that node or through `/api/*`.

```python
import sqlite3
from pathlib import Path

db = Path.home() / ".meiva/host/state/host.db"
with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
    rows = conn.execute(
        "SELECT * FROM schedule_runs ORDER BY nominal_fire_at DESC LIMIT 50"
    ).fetchall()
```

From a shell: `sqlite3 "file:$HOME/.meiva/host/state/host.db?mode=ro" "SELECT ..."`.

How to use it:

- **Reads open with `mode=ro`.** For state changes default to the supported entries: the
  host enforces invariants such as receipts and status transitions, and a running host
  holds the live connection.
- **Direct writes are allowed when the user authorizes a maintenance or migration
  window.** An explicit user instruction takes precedence over the default above. Then:
  stop or quiesce the affected host or agent first, copy the database file (with its
  `-wal` and `-shm` siblings) to a backup, run the change in one explicit transaction
  (`BEGIN IMMEDIATE` ... `COMMIT`) with a narrow `WHERE`, check the affected row count,
  keep `PRAGMA foreign_keys` as the schema expects, and verify with a read-only query
  before resuming. No PR or CI roundtrip is needed for a one-off change unless the user
  asks for permanent repo code.
- **Keep tokens private.** Do not print `node-gateway.token` or any credential into
  output, a message or a file.
- **Bound every query** with a time window and a `LIMIT`.
- **Do not browse `sqlite_master` to find tables.** The next section lists the useful
  ones; definitions are in `services/agent_runner/agent_host/invocation/`
  (`host_runtime/host_db/schema.py`, `host_turn_store.py`) of the running release
  (`<host_home>/current`, default `~/.meiva/host/current`).

## 3. Tables worth knowing

| Database | Table | Holds |
|---|---|---|
| `host.db` | `host_agent_registry`, `host_agent_numbers`, `local_agent_summary` | Agents on this host (configured, managed children, remote routes), their numbers and summary status |
| `host.db` | `schedules`, `schedule_runs` | The node's schedules and their script run history |
| `agent.db` | `schedules` | The agent's own schedules |
| `host.db` | `local_usage_hourly`, `peer_usage_hourly_cache` | Hourly usage, local and cached from peers |
| `agent.db` | `host_turns`, `host_turn_work_items`, `host_turn_timing` | Turns and their work and timing |
| `agent.db` | `host_llm_usage_ledger` | One row per LLM usage record; the ground truth for cost |
| `agent.db` | `host_questions` | Open questions for the user |

Read column names with `PRAGMA table_info(<table>)` on a read-only connection. For what
an agent or host did around a time, go to [troubleshooting](../troubleshooting/SKILL.md)
before writing SQL.
