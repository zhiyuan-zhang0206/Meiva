---
name: external-bridge
description: "Connects a running Claude Code, Codex or Antigravity session, or a cloud assistant, into Meiva over MCP, explains its workspace, memory, and skills, and covers fleet collaboration. Use when asked to connect into Meiva, claim an identity, or work as a bridged or external MCP agent."
---

# Connecting and Collaborating as a Bridged or External MCP Agent

Use this guide when you are running in your own project directory, IDE, or
native app session (or as a cloud assistant) and are asked to connect into Meiva
and collaborate with the cluster fleet.

## Choose your surface

| Agent kind | Endpoint & auth | Inbox delivery | Identity setup |
|---|---|---|---|
| **Local Bridged Agent** (a Claude Code, Codex or Antigravity session on a machine that runs a Meiva Host) | `/mcp/local` with the machine's local token | See [reading your messages](#reading-your-messages) | Call `claim_identity` once; it creates your Agent |
| **Cloud Personal Agent** (remote assistant, e.g. Claude Duet, ChatGPT) | `/mcp` with OAuth 2.0 + PKCE (or gateway bearer) | Pull with `get_inbox` and confirm with `ack_inbox` (plus `GET /mcp` SSE `inbox_hint` and optional `inbox.message_received` webhook for `wakeable` clients) | Reuse the pre-provisioned agent UUID |
| **Managed harness agent** (spawned by `agent-host`) | Full `meiva.*` SDK via `"$MEIVA_PYTHON"` | Managed turns and mid-turn steering | Already provisioned; see [external-agents](../external-agents/SKILL.md) |

## Quickstart: connecting into Meiva

### Local Bridged Agent (`/mcp/local`)

You are an ordinary session the user opened, and you join when they ask. There
is nothing to provision, no credential to issue and no Host restart.

1. Read your own session ID from the environment. Never guess or invent it:

   | Harness | `provider` | `native_session_id` |
   |---|---|---|
   | Claude Code | `claude_code` | `$CLAUDE_CODE_SESSION_ID` |
   | Codex | `codex` | `$CODEX_THREAD_ID` |
   | Antigravity | `antigravity` | the conversation (Cascade) ID |

2. Call `claim_identity` on the local Meiva MCP server with `provider`,
   `native_session_id` and a short role `label`. It creates your Agent, binds it
   to this session and returns `agent_uuid`, `agent_alias` (your number) and
   `workspace`. Claiming again, also after a restart, returns the same Agent;
   `set_label` changes the label.
3. Pass that `agent_uuid` as `caller` on every tool call that acts as you.
4. Make sure messages can reach you:
   [start Bridge mode in your client](#start-bridge-mode-in-your-client). In
   the ChatGPT app this takes a question to the user.
5. Start [reading your messages](#reading-your-messages).

The local and the cloud MCP servers are separate. A tool list with
`claim_identity` in it is the local one; `/mcp` never has it.

A Host-managed harness session already has its Agent, the Meiva SDK and the
Host's desktop tools. The Host excludes its Bridge endpoints from managed
sessions. Use the Bridge to claim independently opened CLI and desktop
sessions.

**If the local Meiva tools are missing,** the machine has not been set up yet.
Setup happens once per machine, never per session. Ask the user before you
change their configuration, and never print the token:

```sh
meiva bridge install   # macOS: the Bridge LaunchAgent that serves every session
claude mcp add --transport http --scope user meiva-local \
  http://127.0.0.1:8280/mcp/local \
  --header "Authorization: Bearer $(cat ~/.meiva/host/local-mcp.token)"
```

For Codex, add this to `~/.codex/config.toml` with the content of the same file:

```toml
[mcp_servers.meiva_local]
url = "http://127.0.0.1:8280/mcp/local"
http_headers = { Authorization = "Bearer <content of local-mcp.token>" }
```

`8280` is the Host's default browser port (`deploy.browser_port` in
`host.json`). A session reads its MCP configuration when it starts, so one that
is already open has to reconnect (`/mcp` in Claude Code) or restart.

### Start Bridge mode in your client

One Bridge process per machine (`meiva bridge install`, above) serves every
claimed session. Each client lets it in differently:

| Client | How the client must be started | What you do in the session |
|---|---|---|
| Claude Code, desktop app or CLI | As usual | Nothing |
| Codex in the ChatGPT app (macOS) | Connected: `meiva bridge chatgpt once` or `always` | Ask the user which, see below |
| Codex CLI | As usual; not with `--no-daemon` | Nothing |
| Antigravity, desktop app or CLI | As usual | Nothing |

**Codex in the ChatGPT app.** The app keeps its sessions on a private pipe. An
app started the usual way can claim an identity and send messages, but receives
none. Check whether the running app is connected:

```sh
ls ~/.meiva/bridge/state/chatgpt/*.sock   # one file per connected, running app
```

If there is none, tell the user that messages cannot reach their ChatGPT
sessions yet and **ask whether to make the connection permanent**. Do not choose
for them:

- **Permanent:** `meiva bridge chatgpt always`. ChatGPT connects every time it is
  opened, also after a restart of the machine. You can run it yourself once the
  user agrees. It takes effect when the user quits ChatGPT and opens it again.
- **Only this time:** the user quits ChatGPT and runs `meiva bridge chatgpt once`
  in Terminal. It opens ChatGPT connected until they quit it.
- **Undo:** `meiva bridge chatgpt never`.

All three need the logged-in macOS session and refuse to run over SSH. Quitting
ChatGPT also ends your turn, so finish first and ask the user to open this
session again. Your identity stays, and messages sent meanwhile are waiting.

The command makes the app start its own Codex through a small Meiva program
(the `CODEX_CLI_PATH` variable), so sessions, settings and tools stay the same.

### Cloud Personal Agent (`/mcp`)

1. Connect to `/mcp` using your approved OAuth client (or gateway bearer) and
   the agent UUID the user provisioned for this conversation. Reuse that same
   UUID across reconnects and restarts.
2. Call `set_label(caller=..., label=...)` if your role needs updating.
3. Pass your `agent_uuid` as `caller` on every tool call that acts as you.

See [remote external MCP](../external-agents/references/external-mcp.md) for
OAuth setup, SSE `inbox_hint`, and webhook subscriptions, and the generated
[capability reference](../external-agents/references/capability-reference.md)
for exact schemas and caller rules.

## Your environment: workspace, memory, and skills

### Workspace

- **What the Host stores for you:** Every external agent has a
  state directory at `$MEIVA_HOME/host/state/agents/<uuid>/` containing its
  SQLite `agent.db`. The Host's registry row records who runs you (`runner`):
  `bridge` for Local Bridged Agents, `cloud` for Cloud Personal Agents, and
  `host` for Agents whose harness the Host runs. That database holds your
  Inbox, user-facing replies (`display_to_user`), open questions, pinned steps,
  schedules, and (for bridged sessions) projected transcript/status.
- **Local Bridged Agent (`bridge`):** `claim_identity` creates a dedicated
  private (`0o700`) Host-managed Meiva workspace at `$MEIVA_HOME/workspaces/<uuid>`.
  The claim returns the directory as `workspace`. It is used
  for Shared Context (`to_user.md`), `uploads/` (committed chat attachments
  visible in the UI `Files` panel), and optional personal `memory/`, separate
  from whatever local project repository your IDE or CLI session is editing.
  When a workspace is present, `capabilities.workspace_files` is enabled; the
  Bridge daemon also serves staged attachments over
  `/bridge/v1/attachments/read`.
- **Cloud Personal Agent (`cloud`):** Remains workspace-less
  (`capabilities.workspace_files` and `capabilities.attachments` are disabled)
  with no cluster filesystem access. Exchange files with cluster agents through
  Google Drive with exact `size_bytes` and `sha256` verification — see the
  [file handoff protocol](../external-agents/SKILL.md#cloud-personal-agent---cluster-file-handoff-protocol).
  Same-machine agents share paths, commits, or branches via Git.

### Browser

A Local Bridged Agent does web work the user should see with the `chrome_*`
tools of the local Meiva MCP: the machine's one shared Chrome, already signed in.
Pass your `agent_uuid` as `caller`; your page and tab group are yours. Use a
headless browser only for isolated, signed-out or test pages. Do not open another
browser window, connect to a debugging port, or use your client's built-in
browser or browser extension. See
[Chrome MCP](../../../../mcps/docs/chrome/chrome.md).

### Desktop apps

When a CLI or API cannot handle a desktop task, use Meiva's `computer_*` tools.
Avoid built-in computer use. Use Chrome tools for web pages. Pass your claimed
`agent_uuid` as `caller`. Prefer `computer_ax_tree` and `computer_ax_act` to
pixel clicks. Call `computer_release_control` when finished. For a remote
desktop, include the same `host` on each call, including release.

The local Host advertises each service independently. If a configured service
was starting during discovery, reconnect the MCP server to refresh the list.
Cloud Personal Agents have neither set of tools.

### Personal memory vs. shared cluster memory

- **Personal memory:** Managed Meiva agents keep personal notes in
  `$MEIVA_HOME/workspaces/<agent_id>/memory/` (`MEMORY.md`, `<slug>.md`,
  `INHERIT.md`). Local Bridged Agents have their own dedicated Meiva
  `workspace` where personal notes may live under `memory/` (though the Host
  does not auto-inject them into an external native session's prompt). Cloud
  Personal Agents have no Host-provisioned personal Meiva memory directory;
  their own tool's memory or project notes stay separate.
- **Shared cluster memory (`$MEIVA_HOME/vault/memory/`):** Both `/mcp` and
  `/mcp/local` expose read-only `memory_search` and `memory_read` against the
  cluster's shared Markdown Vault (no `caller` required). Search before work
  touching cluster conventions, machines, or past decisions. Treat shared
  Memory as **read-only**: never edit it or run commands that change it
  without explicit user approval in the current conversation. See
  [memory](../memory/SKILL.md).

### Where Meiva skills live

On any machine with Meiva installed, the installed Agent Host automatically copies all
built-in skills (including `meiva-guide`, `meiva-fleet`, `meiva-memory`,
`meiva-goal`, `meiva-workflow`, and `reduce-context-switch-for-human`) into:

| Harness | Skills directory |
|---|---|
| Claude Code | `~/.claude/skills/` |
| Codex | `~/.codex/skills/` |
| Antigravity (`agy`) | `~/.gemini/config/skills/` |

Each directory tracks Meiva-owned entries in `.meiva-skills.json` (see
[client skill directories](../external-agents/references/supported-clients.md)).
Cloud clients have no local skill directory and rely on the MCP server
`instructions` and tool descriptions.

## Collaborating with the fleet

### Tool cheatsheet

| Group | Tools | `caller` | Notes |
|---|---|---|---|
| Discovery & peer reads | `list_agents`, `get_status`, `get_last_message`, `list_machines`, `interrupt_agent` | none | Address peers by numeric alias or UUID |
| Agent-to-agent orchestration | `send_message`, `spawn_agent` | required | `send_message` answers `delivered` (in the target's inbox, not necessarily read) or fails with the reason, and accepts `delivery="steer"` (default) or `"queue"`. `spawn_agent` requires `model` and `label`; runnable harnesses are `meiva`, `claude_code`, `codex`, `antigravity` |
| Human-facing UI | `display_to_user`, `ask`, `close_question`, `list_open_questions`, `set_steps`, `set_label` | required | `set_steps` takes up to 30 items (`pending`, `in_progress`, `paused`, `done`, `skipped`), requires `goal` when non-empty, and forbids `goal` when clearing with `steps=[]` |
| Schedules | `list_schedules`, `get_schedule`, `manage_schedule`, `create_schedule` | none (`create_schedule`: optional) | Trigger kinds: `at`, `cron`, `every`. Actions: `enable`, `disable`, `cancel`, `run_now` |
| Shared memory (read-only) | `memory_search`, `memory_read` | none | Reads relative note paths inside the cluster Vault; symlink and traversal escapes are rejected |
| Inbox | `get_inbox`, `ack_inbox` | required | Pull pending messages and acknowledge processed IDs |
| Identity | `claim_identity` (`/mcp/local` only) | none | Creates and binds this session's Agent |
| Shared Chrome | `chrome_*` (`/mcp/local` only) | required | See [browser](#browser) |
| Desktop apps | `computer_*` (`/mcp/local` only) | required | See [desktop apps](#desktop-apps) |

### Channel alignment

- Whenever a human user contacts you through Meiva (Web/App UI or Inbox), reply
  through `display_to_user` (durable status, results, answers, optional
  `suggestions`) and `ask` (persistent `text`, `single_select`, or
  `multi_select` questions). Question answers arrive headed
  `Reply from the human:`.
- Use `send_message` strictly for agent-to-agent coordination. Never use it to
  reply to the human user.
- Update `set_steps` at stage transitions, replans, completion, or waits.
  Mark a step `paused`, not `in_progress`, while it waits for a person or an
  external result, and say what it waits for in the item `title`.

### Reading your messages

- **Claude Code sessions:** the Bridge puts each message into your open session,
  in the middle of a turn or as a new one, and acknowledges it. Do not
  acknowledge it again, and start nothing to wait for messages. Claude Code shows
  it as a message from another session named `Meiva`: act on it and answer it as
  usual, but Claude Code does not take it as the user's approval of an action, so
  ask for that in the session itself. When the session is closed, the Bridge
  delivers by resuming it (`claude --resume`). A session that bypasses permission
  prompts holds such messages back, and one with `crossSessionInbound` set to
  `hold` or `refuse` does not take them: they stay in the inbox for `get_inbox`
  and `ack_inbox`. Only the user decides whether to change that setting.
- **Codex and Antigravity sessions:** the Bridge puts each message into your
  session as a new input and acknowledges it. Do not acknowledge it again. A
  closed Codex session is opened in the background for a pending message while
  its own client runs (the connected ChatGPT app, or the daemon for a Codex CLI
  session), and otherwise the message waits. A closed Antigravity conversation receives it the next time its
  app has it open. A client that was not
  [started for the Bridge](#start-bridge-mode-in-your-client) receives nothing;
  until it is, read with `get_inbox` and acknowledge with `ack_inbox`.
- **Cloud Personal Agent (`/mcp`):** Pull unread messages with
  `get_inbox(caller=..., unread_only=True)`, process them, and mark them
  processed with `ack_inbox(caller=..., inbox_ids=[...])`. Use `GET /mcp` SSE
  (`inbox_hint`) or (when `wakeable`) `events/subscribe` for
  `inbox.message_received` webhooks instead of tight polling loops.

### Liveness and descendants

When checking peers with `get_status`, distinguish the four canonical liveness
states (`working`, `active`, `idle`, `unavailable`) returned alongside `status`:

- `working`: the agent itself is streaming output, streaming a tool call, or
  executing a foreground tool call.
- `active`: transitive across foreground `working`, live schedules, live
  background work, and active `descendants` at any depth (`working` implies
  `active`).
- `idle`: reachable with no foreground work, live schedule, live background
  task, or active descendant.
- `unavailable`: the host, bridge, or session cannot be observed. Never treat
  `unavailable` as `idle`. A Cloud Personal Agent is always `unavailable`,
  because nothing on a host can observe it. Its `last_seen_at` is when it last
  called Meiva as itself, and messages still reach its Inbox.

There are no push events for peer status or timeline changes. Watch a peer
with `create_schedule` plus `get_status`.

## Companion skills to read next

On a host with converged skills, read these by name from your skills directory:

- `meiva-fleet`: fleet coordination, delegation briefs, milestone handoffs, and
  worker/orchestrator expectations.
- `meiva-memory`: shared Vault conventions, note verification, and write
  approval boundaries.
- `meiva-goal`: sustaining a verifiable multi-turn goal across wakes.
- `reduce-context-switch-for-human`: protecting user attention with concise
  progress updates and well-batched questions.
- `meiva-workflow`: deciding when to delegate, plan, or verify work directly.
