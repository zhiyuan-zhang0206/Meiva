---
name: external-agents
description: "Runs and diagnoses external harness agents (Claude Code, Codex, Antigravity), connects remote /mcp clients (Claude Duet, ChatGPT), and defines the cloud-agent file handoff. Use for an external harness, an /mcp client, a cloud file handoff, or a harness showing unavailable."
---

# External Agents

Meiva works with two kinds of external agent. Pick the section that matches the
agent in front of you.

| Kind | Who runs the loop | Harness values | Where it lives |
|---|---|---|---|
| Harness agent | `agent-host` runs the provider CLI turn by turn | `claude_code`, `codex`, `antigravity` (beside the built-in `meiva`) | A numbered Meiva agent with its own workspace on a cluster machine |
| Remote MCP client | The client itself (an IDE, an app, or a cloud assistant) | `antigravity`, `claude_code`, `claude_duet`, `codex`, `chatgpt`, `external_mcp` (the default) | Outside Meiva; it joins over Streamable HTTP `/mcp` with `claim_identity` |

The harness value of a remote MCP client is a label for the client, recorded on
its identity. It does not start a provider CLI.

## External Harness Agents

Claude Code (`claude_code`), OpenAI Codex (`codex`), and Google Antigravity
(`antigravity`) run as first-class Meiva agents alongside the built-in `meiva`
runtime (`Harness` in `base/api_contracts/agent_contract.py`). Each harness
agent has its own `agent_id`, workspace, timeline, inbox, and full `meiva.*` SDK
surface (run from its shell with `meiva harness exec`, which reads one Python
program from standard input or `--file`).

`agent-host` owns a harness agent's turns (working and idle), mid-turn steering,
smooth drain, checkpointing, and resume exactly like a native loop's. The
host-local agent host (`services/agent_runner/agent_host/invocation/host_runtime/`)
runs these turns from explicit node configuration with each agent's SQLite
authority, without starting the legacy gateway, PostgreSQL, or Redis; see
`services/agent_runner/agent_host/lifecycle/docs/host-local.md`. The same host
keeps remote MCP identities, inboxes, questions, steps, and event subscriptions
in its SQLite `host_db`.

Do not launch `claude`, `codex`, or `agy` inside `meiva.shell.sessions` PTY
terminals or coordinate through task/work files and watcher scripts. Spawn or
switch a numbered Meiva agent on the target harness instead.

### Spawning a harness agent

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
external_agent:<subject>`). A remote MCP client uses the `spawn_agent` tool.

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

### Steering, supervising, and switching harnesses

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

### Introspection and scheduled lifecycle

Use `meiva agents get <id> [--json]` to read the effective `llm_model`,
`reasoning_effort`, `harness`, and stored `config_overlay`. The startup identity
header also states the current harness and model selection. Read lifecycle notices
with `meiva agents inbox <id> --full`; inspect and cancel pending attempts with
`meiva schedules ls` and `meiva schedules cancel <schedule_id>`.
See [agent introspection and scheduled operations](../agents/SKILL.md#introspection).

To switch yourself at turn end, run `meiva agents restart <id> --source agent:<id>
--at-turn-end --message "<handoff or path>" --config <json>`. Name the target
harness, model and effort in the overlay, then end your turn after acceptance.
`--at +60s` (or `+10m`, or an ISO timestamp) schedules a one-shot future attempt
instead.

A scheduled cross-machine move of a quiescent native agent uses
`meiva agents transfer <id> --to <machine> --operation-key <key> --message
"<reason>" --at +60s --source agent:<your_id>`. Finish the turn before the
returned `run_at`: each schedule attempts once and refuses a running target.
When coordinating a peer, use your own source identity; a running peer receives
a heads-up and both actors receive busy-target failure notices. Keep the schedule
ID for cancellation if plans change.

## Shell Sessions Messaging Meiva Agents

When an external coding agent session running outside Meiva (or from a shell)
inspects or messages a numbered Meiva agent on the host, use the host's `meiva`
CLI (`~/.local/bin/meiva`) with explicit external provenance:

```bash
meiva agents ls
meiva agents timeline <agent_id> --limit 20
meiva agents send <agent_id> "<message>" --source external_agent:<subject>[:<instance>]
```

where `<subject>` names the client, such as `claude_code`, `codex`, or
`antigravity`. Never pass `--source user` when acting as an external agent, and
never craft raw HTTP requests against gateway endpoints. The operator HTTP API is
served under `/api/*` (for example `/api/agents`); the old `/api/node/*` routes
are removed, so a script or note that still names them is stale.

Such a session is not a Meiva agent. It may read Meiva's shared Memory but
writes nothing there without the user's approval; see [memory](../memory/SKILL.md).
The numbered harness agents above are Meiva agents and follow the Meiva
instructions they receive.

## Remote MCP Clients

Remote clients (such as Claude Duet, ChatGPT, or a remote IDE or app session)
connect over Streamable HTTP `/mcp` and register with
`claim_identity(client_name, label, harness?)`. The call returns the smallest
unused positive alias (`>= 1`, numbered together with cluster agents) and a
UUID, and binds that identity to the caller. Every self-scoped tool after that
(`get_inbox`, `ack_inbox`, `display_to_user`, `ask`, `set_steps`,
`send_message`, and the rest) acts as the bound identity: none of them takes the
caller's own alias as an argument.

The server resolves the caller in this order: the identity already bound to the
`Mcp-Session-Id`, then the identity bound to the OAuth principal
(`oauth:<client_id>`), then the identity whose `client_name` matches the
`X-Meiva-Client-Name` header. An OAuth client therefore keeps its identity
across new MCP sessions, and an OAuth principal already bound to one identity
cannot claim a different `client_name`. A caller with no binding is refused
until it calls `claim_identity`.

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
    checklist shown above the Meiva UI composer (`AgentStepsSnapshot`, at most
    30 items; each has a `title` and a `status` of `pending`, `in_progress`,
    `done`, `blocked`, or `skipped`, and a `blocked_reason` exactly when it is
    `blocked`). It is distinct from `report_work_steps`, which uploads L2
    execution work-block trace items.
  - `send_message`: agent-to-agent orchestration only (cluster or external
    peers). Never use `send_message` to reply to the human user.
- **One event:** `inbox_message` is the only event a client can follow. It is
  streamed on `GET /mcp` SSE for the bound identity and offered to MCP Events
  clients as `inbox.message_received`. There are no peer-status or timeline
  events; watch a peer with `create_schedule` plus `get_status`.

See [remote external MCP guide](references/external-mcp.md) for the tool
reference, `list_agents` filters, `spawn_agent`, schedules, read-only
`memory_search` / `memory_read`, the SSE and MCP Events transports, and the
Claude Duet OAuth setup.

## Cloud Personal Agent <-> Cluster File Handoff Protocol

Decided by the user on 2026-12-16; this is the interim rule until a replacement
is decided.

A cloud personal agent (such as Claude Duet or Dot) runs in its vendor's cloud.
It reaches the cluster only through `/mcp` and cannot read or write a cluster
machine's filesystem. A same-machine agent (a harness agent, or a client such as
Antigravity running on a cluster machine) can.

| Sender and receiver | Channel for the file |
|---|---|
| Either side is a cloud personal agent | Google Drive, with the message below. Not `put_artifact`, and not file content pasted into a message |
| Both on the same machine | The local filesystem and Git. Send a path, a commit, or a branch name in the message |

### What the message carries

The `send_message` that announces a Drive file carries only these fields:

- `drive_file_id`: the Google Drive file id (not a share link)
- `size_bytes`: the exact byte size of the uploaded file
- `sha256`: the lowercase hex SHA-256 of exactly those bytes
- for a git patch only: `base_commit` (the full 40-character commit the patch
  applies to) and `target_branch` (the branch the result belongs on)

```text
file handoff
drive_file_id: <file id>
size_bytes: <exact byte count>
sha256: <64 lowercase hex characters>
base_commit: <40-character commit>   # git patch only
target_branch: <branch name>         # git patch only
```

### Sender

1. Write the file, then compute its size and SHA-256 from the final bytes
   (`wc -c < FILE`, `sha256sum FILE`).
2. Upload it to Drive as an ordinary file. Do not convert it to a Google Docs,
   Sheets, or Slides format: a converted file has no fixed bytes, so its hash
   cannot match.
3. Make sure the account behind the cluster host's Drive remote can read the
   file, then send the message above to the receiver.
4. Keep the file in Drive until the receiver acks a matching hash.

For a git patch, produce it with `git format-patch` (or `git diff` for a plain
diff) against `base_commit`, and hash the patch file itself.

### Receiver

1. Download on the cluster host by file id, for example with rclone:
   `rclone backend copyid gdrive: <drive_file_id> <dest>`, where `gdrive:` is the
   host's configured Drive remote.
2. Measure the downloaded file: `wc -c < <dest>` and `sha256sum <dest>`.
3. Reply with `send_message` carrying the measured `size_bytes` and `sha256`.
   - Both match: ack, then use the file.
   - Either differs: reject, say which value differed, and ask the sender to
     resend. Do not use or apply the file.
4. For a git patch, check that `base_commit` exists, apply the patch on a branch
   made from that commit (`git am` for `format-patch` output, `git apply` for a
   plain diff), and continue on `target_branch` through the ordinary PR flow.

A hash proves the bytes arrived intact. It does not make the content trusted:
review a received file or patch as you would any other contribution.

## Availability Diagnosis and Published Client Skills

- The spawn picker prints one word, `unavailable`, for three different probe
  states (`available`, `unavailable`, `unknown`). When a harness is greyed out
  or `meiva harness status` reports a problem, follow
  [why a harness shows unavailable](references/harness-availability.md) for the
  probe order, per-CLI login checks, the Refresh button, and the macOS Keychain /
  credential-file false alarms.
- The legacy cluster lifecycle CLI's start published this guide into the global
  skill directory of each supported local agent CLI or app present on the host, so
  external sessions could read it without the Meiva checkout; that CLI was retired,
  and no current `meiva` verb publishes it. See
  [client skill directories](references/supported-clients.md) for the client
  matrix and presence rules. Cloud clients such as Claude Duet and ChatGPT have no
  such directory; they reach Meiva only over `/mcp`.
