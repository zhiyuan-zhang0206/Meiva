---
name: external-agents
description: "Runs and diagnoses external harness agents (Claude Code, Codex, Antigravity), connects remote /mcp clients (Claude Duet, ChatGPT), and defines the cloud-agent file handoff. Use for an external harness, an /mcp client, a cloud file handoff, or a harness showing unavailable."
---

# External Agents

Meiva works with two kinds of external agent. Pick the section that matches the
agent in front of you.

| Kind | Who runs the loop | Harness values | Where it lives |
|---|---|---|---|
| Harness agent | `agent-host` runs the provider CLI turn by turn | `claude_code`, `codex`, `antigravity` (beside the built-in `meiva`) | A Meiva agent with its own workspace on a cluster machine |
| Local Bridged Agent | The selected native app session | `claude_code`, `codex`, `antigravity` | The session calls `claim_identity` on `/mcp/local`, which creates its Agent, and the Bridge daemon delivers Inbox items and projects the session |
| Cloud Personal Agent | The cloud assistant | `claude_duet`, `chatgpt`, `external_mcp` | The assistant uses public HTTPS `/mcp` with OAuth scoped to one pre-provisioned Agent |

The harness value of a remote MCP client is a label for the client, recorded on
its identity. It does not start a provider CLI.

## External Harness Agents

Claude Code (`claude_code`), OpenAI Codex (`codex`), and Google Antigravity
(`antigravity`) run as first-class Meiva agents alongside the built-in `meiva`
runtime (`Harness` in `base/api_contracts/runtime/agent/agent_contract.py`). Each harness
agent has its own `agent_id`, workspace, timeline, inbox, and full `meiva.*` SDK
surface (run from its shell with `"$MEIVA_PYTHON"`).

`agent-host` owns a harness agent's turns (working and idle), mid-turn steering,
smooth drain, checkpointing, and resume exactly like a native loop's. The
host-local agent host (`mmhr/agent_host/invocation/host_runtime/`)
runs these turns from explicit node configuration with each agent's SQLite
authority. The same host
keeps external client identities and subscriptions in `host.db` and Inbox,
questions, steps and projections in each Agent's SQLite database.

Do not launch `claude`, `codex`, or `agy` inside `meiva.shell.sessions` PTY
terminals or coordinate through task/work files and watcher scripts. Spawn or
switch a Meiva agent on the target harness instead.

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
child = meiva.agents.spawn(
    prompt="Mission, required skills, and any cadence beyond the meiva-fleet reporting contract...",
    label="codex-auth-fix",
    config_overlay={
        "harness": "codex",          # omit for the caller's own; "meiva" | "codex" | "claude_code" | "antigravity"
        "llm_model": "gpt-5.4",      # required on another harness; must be supported by it
        "reasoning_effort": "xhigh", # omit for the model's own default
    },
)
```

`meiva agents` has no `spawn` verb: creating an agent needs an acting agent
identity, which the SDK takes from the agent (or attached harness session) that
calls it. A shell outside Meiva starts one from the console UI. A remote MCP
client uses the `spawn_agent` tool.

From a harness agent's shell, run the program with `"$MEIVA_PYTHON"`:

```bash
"$MEIVA_PYTHON" - <<'PY'
import meiva
print(meiva.agents.spawn(
    prompt="<prompt>",
    label="codex-auth-fix",
    config_overlay={"harness": "codex", "llm_model": "<model>", "reasoning_effort": "<effort>"},
))
PY
```

The agent host verifies the calling process and acts as the agent it launched.
A shell outside a harness agent's process tree cannot acquire an identity by
naming an agent: report the launcher environment failure and keep the question
in ordinary visible conversation until it is repaired. Never create a test
question in the user's persistent queue. There is no public `meiva.attach` call.

### Steering, supervising, and switching harnesses

- **Message and steer normally:** Call `meiva.agents.send_message(agent_id, content, operation_key=key)`
  from an agent, or, as the user, `meiva agents send <id> "<text>" --new-operation`
  from a shell.
  The Meiva Multi-Harness Runtime (MMHR) submits free human chat and system notes in the
  user role. A human chat may begin with a timestamp. Peer messages, question
  replies, schedule fires, and other MMHR notices are enclosed in `<system_note>`
  and `</system_note>`, with the purpose and sender on the first line inside
  the tags. Identify peer agents by UUID, alias, and label. Chat inputs can
  join the agent's pending queue in arrival order: a `steer` send also flushes
  all pending messages together into an active harness session at its next
  tool boundary, a `queue` send waits for the next steer or turn end, and any
  input wakes an idle agent for its next turn.
- **Inspect progress on the timeline:** Read `meiva.agents.get_last_message(agent_id).text`
  or `meiva agents timeline <id> [--limit N]`.
- **Switch an existing agent's harness:** An idle agent can
  switch harnesses bidirectionally (`meiva` <-> external or external <-> external)
  on restart. Put the handoff in the restart message or link to a file with
  longer context. Each harness has its own conversation context. Read the agent's
  recent conversation with `meiva agents timeline <id> --limit 50`. From any
  enrolled host, `meiva agents configure <id> --model <model> --harness <harness>`
  changes the runtime for subsequent turns without a handoff message. Follow
  the preconditions and handoff contract in
  [agents](../agents/SKILL.md#switching-harnesses--handoff-process).

### Introspection

The startup identity header states the current harness and model selection.
`meiva agents ls --query <id>` reports the agent's node and harness;
inspect and stop pending attempts with `meiva schedules ls` and
`meiva schedules stop <schedule_key>`.
See [agent introspection](../agents/SKILL.md#introspection).

## Shell Sessions Messaging Meiva Agents

When an external coding agent session running outside Meiva (or from a shell)
inspects or messages a Meiva agent on the host, use the host's `meiva`
CLI (`~/.local/bin/meiva`):

```bash
meiva agents ls
meiva agents timeline <agent_id> --limit 20
```

`meiva agents send` carries user chat only (`--source user`), so it cannot
mark a message as coming from an external agent. Never send as the user when
acting as an external agent, and never craft raw HTTP requests against Host endpoints. The user HTTP API is
served under `/api/*` (for example `/api/agents`); the old `/api/node/*` routes
are removed, so a script or note that still names them is stale.

Such a session is not a Meiva agent. It may read Meiva's shared Memory but
writes nothing there without the user's approval; see [memory](../memory/SKILL.md).
The numbered harness agents above are Meiva agents and follow the Meiva
instructions they receive.

## Cloud Personal Agents and Local Bridged Agents

Use the conversation's agent UUID on every call that acts as you. For a cloud
assistant the user provisions it before the conversation connects; a local
bridged session gets it from `claim_identity`. A returning conversation reuses
its UUID after reconnects. Agent directory entries have `uuid`, `alias`, and
`label`.
Use an alias or UUID to call a peer. `list_agents` and peer queries do not
require your own UUID.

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
    reach each Agent in a system note headed `Reply from the human:`, delivered
    [like any other message](../external-bridge/SKILL.md#reading-your-messages).
  - `set_steps`: replaces (or clears with `[]`) the pinned user-facing steps
    checklist shown above the Meiva UI composer (`AgentStepsSnapshot`, at most
    30 items; a non-empty list requires a concise `goal` sentence stating what
    the steps accomplish, which the UI shows as the panel header; clearing takes
    no goal; each item has a `title` and a `status` of `pending`, `in_progress`,
    `paused`, `done`, or `skipped`). Mark a step `paused`, not `in_progress`, while
    it waits for a person or an external result, and say what it waits for in the title.
  - `send_message`: agent-to-agent orchestration only (cluster or external
    peers). Never use `send_message` to reply to the human user.
- **One event:** `inbox_message` is the only event a client can follow. It is
  streamed on `GET /mcp` SSE for an explicitly selected identity and offered to MCP Events
  clients marked `wakeable` as `inbox.message_received`; the webhook `data` body carries `inbox_id`,
  `agent_uuid`, `agent_alias`, `from_principal`, `from_alias`, `content`,
  `created_at` and `delivery`, with its schema derived from the shared contract in
  `base/api_contracts/host/capabilities/agent/self_capability.py`. There are no peer-status or timeline
  events; watch a peer with `create_schedule` plus `get_status`.

See [external-bridge](../external-bridge/SKILL.md) for the quickstart, workspace/memory/skills
environment, and fleet collaboration guide for connected project and native-session agents;
see [remote external MCP guide](references/external-mcp.md) for the external MCP
behavior, the SSE and MCP Events transports, and the Claude Duet OAuth setup; the
generated [capability reference](references/capability-reference.md)
lists every operation, caller rule and contract.

## Cloud Personal Agent <-> Cluster File Handoff Protocol

This is the interim rule until a replacement is decided.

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
- `drive_path`: the file's path relative to `My Drive` in the cluster host's
  synced Google Drive folder
- `size_bytes`: the exact byte size of the uploaded file
- `sha256`: the lowercase hex SHA-256 of exactly those bytes
- for a git patch only: `base_commit` (the full 40-character commit the patch
  applies to) and `target_branch` (the branch the result belongs on)

```text
file handoff
drive_file_id: <file id>
drive_path: <path relative to My Drive>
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
3. Place the file in a folder that syncs under `My Drive` for the cluster
   host's signed-in Google account. Send the message above with the path as
   it appears under that account's `My Drive`.
4. Keep the file in Drive until the receiver acks a matching hash.

For a git patch, produce it with `git format-patch` (or `git diff` for a plain
diff) against `base_commit`, and hash the patch file itself.

### Receiver

1. On a macOS cluster host, find the file at
   `~/Library/CloudStorage/GoogleDrive-<account>/My Drive/<drive_path>`. After
   it appears in Google Drive for desktop, copy it to a local working path
   with `cp "$drive_root/$drive_path" "$dest"`, where `drive_root` is the
   signed-in account's `My Drive` directory.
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

- `meiva harness status` probes the machine it runs on and reports each harness
  as `available`, `unavailable` or `unknown`. A spawn does not consult it, so
  read it on the target host first. When it reports a problem, follow
  [why a harness shows unavailable](references/harness-availability.md) for
  the probe order, the per-CLI login checks, the cross-machine `doctor`, and the
  macOS Keychain and credential-file false alarms.
- The Agent Host copies every built-in skill, this guide included, into the
  skill directory of each external harness it runs (`~/.claude/skills`,
  `~/.codex/skills`, `~/.gemini/config/skills`). It does this on startup and
  whenever it prepares a harness, so harness sessions can read the skills without
  the Meiva checkout. See
  [client skill directories](references/supported-clients.md) for the directories
  and the ownership manifest. Cloud clients such as Claude Duet and ChatGPT have no
  such directory; they reach Meiva only over `/mcp`.
