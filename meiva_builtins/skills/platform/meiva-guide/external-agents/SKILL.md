---
name: external-agents
description: "Spawns, switches, and diagnoses external harness agents (Claude Code, Codex, Antigravity) and client skill directories. Use when running an agent on an external harness or checking why a harness shows unavailable."
---

# External Harness Agents

Claude Code (`claude_code`), OpenAI Codex (`codex`), and Google Antigravity
(`antigravity`) run as first-class Meiva agents alongside the built-in `meiva`
runtime. Each external harness agent has its own `agent_id`, workspace
(`$MEIVA_HOME/workspaces/<agent_id>`), timeline, inbox, and full `meiva.*` SDK
surface (run from its shell with `meiva harness exec`, which reads one Python
program from standard input or `--file`).

`agent-host` owns a harness agent's turns (working and idle), mid-turn steering, smooth drain, checkpointing, and resume
exactly like a native loop's. Do not launch `claude`, `codex`, or `agy` inside
`meiva.shell.sessions` PTY terminals or coordinate through task/work files and
watcher scripts — spawn or switch a numbered Meiva agent on the target harness
instead.

## Spawning an External Harness Agent

Use `meiva-workflow` to decide whether delegation serves the task, define the
mission and verification criteria, and name the required skills in the spawn
prompt.

Check live harness availability and supported models on the host before
spawning:

```sh
meiva harness status
```

Spawn a fresh agent on `codex`, `claude_code`, or `antigravity` with the
`harness` key of `config_overlay`, the same key `restart` uses to switch later;
the other arguments are the ordinary spawn ones:

```python
child_id = meiva.agents.spawn(
    prompt="Mission, required skill(s), and milestone report-back contract...",
    label="codex-auth-fix",
    config_overlay={
        "harness": "codex",          # "meiva" (default) | "codex" | "claude_code" | "antigravity"
        "llm_model": "gpt-5.4",      # required on another harness; must be supported by it
        "reasoning_effort": "xhigh", # required when the model has effort options; omit otherwise
    },
)
```

`meiva agents` has no `spawn` verb: creating an agent needs an acting agent
identity, which the SDK takes from the agent (or attached harness session) that
calls it. A shell outside Meiva either starts one from the console UI or asks an
existing agent to spawn it (`meiva agents send <agent_id> "..." --source
external_agent:<subject>`).

From an attached harness shell, `meiva harness exec` reads the Python program from
standard input:

```bash
meiva harness exec <<'PY'
import meiva
print(meiva.agents.spawn(
    prompt="<prompt>",
    label="codex-auth-fix",
    config_overlay={"harness": "codex", "llm_model": "<model>", "reasoning_effort": "<effort>"},
))
PY
```

A bridge-launched shell may also call the SDK directly with `"$MEIVA_PYTHON"`.
Identity-dependent operations, including `meiva.ui.ask`, resolve that shell's
registration lazily on first use. `meiva harness exec` uses the same registration;
its handle defaults to `MEIVA_HARNESS_HANDLE`. `--agent-id` only checks the expected
identity. A shell missing that environment cannot acquire identity by naming an
agent: report the launcher environment failure and keep the question in ordinary
visible conversation until it is repaired. Never borrow a handle or create a test
question in the user's persistent queue. There is no public `meiva.attach` call.

## Steering, Supervising, and Switching Harnesses

- **Message and steer normally:** Call `meiva.agents.send_message(agent_id, content)`
  from an agent, or `meiva agents send <id> "<text>" --source ...` from a shell.
  While a harness turn is running, non-control inbound messages (`user`,
  `agent`, `external_agent`, `system_note`) are batch-steered mid-turn into the
  active harness session. If the agent is idle, the message wakes it for its next turn.
- **Inspect progress on the timeline:** Read `meiva.agents.get_last_message(agent_id)`
  or `meiva agents timeline <id> [--limit N]`.
- **Switch an existing agent's harness:** An idle agent can
  switch harnesses bidirectionally (`meiva` <-> external or external <-> external)
  via `meiva agents restart <id> --message <handoff> --config <json>`. Put the
  handoff in the message or link to a file with longer context. Each harness has
  its own conversation context. Read the departing harness's recent history
  with `meiva agents timeline <id> --epoch previous --limit 50`. Follow
  the preconditions and handoff contract in
  [agents](../agents/SKILL.md#switching-harnesses--handoff-process).

## Introspection

Use `meiva agents get <id> [--json]` to read the effective `llm_model`,
`reasoning_effort`, `harness`, and stored `config_overlay`. The startup identity
header also states the current harness and model selection. Read lifecycle notices
with `meiva agents inbox <id> --full`; inspect and cancel pending attempts with
`meiva schedules ls` and `meiva schedules cancel <schedule_id>`.
See [agent introspection and scheduled operations](../agents/SKILL.md#introspection).

The `--at` examples below require the companion scheduled agent lifecycle
implementation (PR B) to be deployed; check the deployed commands' `--help`
for flag availability.

To switch yourself at turn end, run `meiva agents restart <id> --source agent:<id>
--at-turn-end --message "<handoff or path>" --config <json>`. Name the target
harness, model and effort in the overlay, then end your turn after acceptance.

A scheduled cross-machine move uses `meiva agents transfer <id> --to <machine>
--operation-key <key> --message "<reason>" --at +60s --source agent:<your_id>`. Finish the turn before
the returned `run_at`: each schedule attempts once and refuses a running target.
When coordinating a peer, use your own source identity; a running peer receives
a heads-up and both actors receive busy-target failure notices. Keep the schedule
ID for cancellation if plans change.

## External Sessions Messaging Meiva Agents

When an external coding agent session running outside Meiva (or from a shell)
inspects or messages a numbered Meiva agent on the host, use the host's `meiva`
CLI (`~/.local/bin/meiva`) with explicit external provenance:

```bash
meiva agents ls
meiva agents timeline <agent_id> --limit 20
meiva agents send <agent_id> "<message>" --source external_agent:<subject>[:<instance>]
```

where `<subject>` is `claude_code`, `codex`, or `antigravity`. Never pass
`--source user` when acting as an external agent, and never craft raw HTTP
requests against gateway endpoints.

Such a session is not a Meiva agent. It may read Meiva's shared Memory but
writes nothing there without the user's approval; see [memory](../memory/SKILL.md).
The numbered harness agents above are Meiva agents and follow the Meiva
instructions they receive.

## Remote External MCP Clients & Channel Alignment

Remote external agents (such as Claude Duet or remote IDE/app sessions connecting
over Streamable HTTP `/mcp`) register via `claim_identity` (receiving a stable
`alias >= 9000` and UUID) and read inbound messages with `get_inbox` / `ack_inbox`.

- **Channel-Alignment Rule:** Whenever a human user initiates an interaction
  through a Meiva channel (Meiva Web/App UI or Meiva cluster inbox), the
  external agent **must** reply through Meiva's user-facing MCP tools
  (`display_to_user` and `ask`), not only in the external agent's native IDE or
  app UI, because the user's attention is often on Meiva UI.
- **Strict Semantic Separation:**
  - `display_to_user`: durable human-facing status/results/answers (rendered in
    Meiva UI with unread notification state and optional `suggestions` quick
    replies).
  - `ask` / `close_question` / `list_open_questions`: structured persistent
    questions (`text`, `single_select`, `multi_select`) in Meiva UI; answers
    return to `get_inbox` with `Re: question #<id>` blocks.
  - `set_steps`: replaces (or clears with `[]`) the pinned user-facing progress
    checklist shown above the Meiva UI composer (`AgentStepsSnapshot`); strictly
    distinct from `report_work_steps` (which uploads L2 execution work-block
    trace items).
  - `send_message`: agent-to-agent orchestration only (cluster or external
    peers) — never use `send_message` to reply to the human user.

See [remote external MCP guide](references/external-mcp.md) for `list_agents`
filters, `spawn_agent`, `interrupt_agent`, `list_machines`, schedules,
read-only `memory_search` / `memory_read`, `GET /mcp` SSE / MCP Events (`events/*`),
and Claude Duet Remote MCP OAuth setup.

## Availability Diagnosis and Published Client Skills

- The spawn picker prints one word — `unavailable` — for three different probe
  states (`available`, `unavailable`, `unknown`). When a harness is greyed out
  or `meiva harness status` reports a problem, follow
  [why a harness shows unavailable](references/harness-availability.md) for the
  probe order, per-CLI login checks, and macOS Keychain / credential-file false
  alarms.
- `meiva start` converges this guide into the global skill directory of each
  supported external client present on the host so external sessions can read
  it without the Meiva checkout. See
  [client skill directories](references/supported-clients.md) for the client
  matrix and presence rules.
