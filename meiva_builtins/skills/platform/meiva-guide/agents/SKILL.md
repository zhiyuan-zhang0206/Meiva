---
name: agents
description: "Manages and communicates with Meiva agents and configuration overlays. Use when listing, reading timelines, messaging, spawning, restarting, stopping, or configuring agents."
---

# Agent-Level Concepts

This sub-skill covers the concepts that live at the agent layer: agents
themselves, commands, and schedules.

## Agents

An **agent** is a persistent identity with a conversation and workspace. It is
working while processing a turn and idle between turns. When work is complete,
report the result and end the turn.

- `spawn` — start a brand-new agent.
- `fork_from` — copy another agent's conversation state into a new one.
- `restart` — finish current turn, then restart as a fresh process under the
  same `agent_id` (mandatory `message` explaining the restart reason; optional
  `config_overlay` to change model, effort, or switch harness; a harness switch
  shares no conversation, so the `message` must carry the handoff, see
  [Switching Harnesses](#switching-harnesses--handoff-process)).
- `interrupt` — stop the agent's running turn now so it reads your message
  (`meiva.agents.interrupt(agent_id, message)`).
  The mandatory `message` is your reason: the agent is told its turn was
  interrupted by you and then receives the message as a chat from you. The agent
  stays alive; its background work and shell sessions keep running. Use
  `send_message` when you do not need the running turn to stop.
- `display_to_user` controls whether the agent appears in the user's sidebar,
  independently of work status.
  Set it explicitly at spawn to make a new agent visible. A human contacting the
  agent can make it visible again.
- `release` — an operator recovery operation. It stops the current turn, closes the
  resident harness and owned shells, and cancels its unfinished schedules. The agent becomes idle with its history and workspace.
  A later message can start a new turn. The optional message is read on that turn.
- `transfer` — move an idle native agent and its workspace directory to another
  machine. A transfer requires a quiescent target.

State machine: `working ⇄ idle`.

Agent-to-agent and external-to-agent communication:

- **Inside a Meiva agent (SDK):** `meiva.agents.send_message(agent_id, content)` —
  accept a message and wake the target if idle, without waiting for a reply. Use
  `list_agents(query=...)` to find agents by label or exact ID. Each row's
  `spawner` names its recorded spawner.
- **From a shell (human operator or external coding agent):** use the host's
  `meiva` CLI (`meiva agents ls`, `meiva agents timeline <agent_id> [--limit N] [--after-id ID]`,
  and `meiva agents send <agent_id> "<content>" --new-operation`).
  - `send` carries operator chat only: `--source` accepts only `user` (the default).
  - A new send needs `--new-operation`, which prints its retry key; after a lost
    response, repeat the send with `--client-message-id KEY` instead.
  - Never craft raw HTTP requests against gateway endpoints using local cluster
    secrets; always go through `meiva agents send` so provenance and idempotency
    contracts hold.

Each agent can have a **label** (`meiva.self.set_label`) — a
human-readable role/name that persists once set; it is also stated in the
agent's own agent-ID context note at each window establishment.

SDK reference: `meiva.agents` (`spawn` / `send_message` / `interrupt` /
`get_status` / `get_last_message` / `list_agents`).

## Switching Harnesses & Handoff Process

An agent's harness (the runtime loop it runs on: `meiva`, `claude_code`, `codex`,
`antigravity`) can be switched bidirectionally (`meiva` <-> external,
or external <-> external) via `restart` with a config overlay. A new agent picks its
harness the same way: `meiva.agents.spawn(..., config_overlay={"harness": "codex", "llm_model": "<model>", "reasoning_effort": "<effort>"})`
(`spawn` has no separate `harness` argument).

Each harness has its own conversation context. The new harness receives the
restart handoff in its first note. Read the agent's recent conversation with:

```bash
meiva agents timeline <agent_id> --limit 50
```

Write the handoff in the restart message across all entry points. If it is
longer than a few paragraphs, write it to a file and point to its path.

- **Gateway REST API**: `POST /api/agents/{agent_id}/restart` with body `{"message": "<handoff or path>", "config_overlay": {"harness": "...", "llm_model": "<model>", "reasoning_effort": "<effort>"}}`
- **Local Agent Host CLI**: `meiva agents configure <agent_id> --model <model> --harness codex --reasoning-effort <effort>`
  changes the runtime for subsequent turns (`--clear` restores the birth configuration).
  It carries no message, so it delivers no handoff.

### Preconditions, Invariants & Handoff Process
1. **Agent State**: The agent must be idle. A working
   agent will be rejected with `409 Conflict` (a self restart
   waits for the current turn to end).
2. **Mandatory Message**: `message` is mandatory across all restart calls (minimum
   1 non-whitespace character). For a harness switch it is also the handoff (item 4).
3. **Model Compatibility**: A harness switch must name the target harness's `llm_model`
   and, when that model has effort options, its `reasoning_effort` in the overlay; the
   previous harness's model and effort never carry over. Changing `llm_model` on the same
   harness likewise requires naming `reasoning_effort` (a model without effort options takes none).
4. **Handoff in the message**: The new harness receives the restart `message` in its first note.
   Put what it needs to continue in it: the goal and current
   state, what is done and what is next, open decisions and pitfalls, and where things are
   (repo paths, branches, worktrees, ids of agents you wait on). Include who will wake whom,
   on what event, and where to resume. When that is more than a few paragraphs, write
   a handoff file in the agent's workspace (`HANDOFF.md`: workspace
   layout, git branches and active worktree paths, active investigations, key invariants,
   optionally a git bundle or archive when switching machines) and make the message a short
   summary plus its absolute path, for example
   `"Switching to codex. Goal: finish the migration PR. State: tests green, review pending. Reviewer #17 will message you (agent #42) when the review is ready. Resume by addressing the review. Read /home/me/.meiva/workspaces/42/HANDOFF.md for details."`
   The new harness has the files, memory, agents and schedules you had, not your conversation.
   A switch without a handoff starts cold.
5. **Session records are kept**: Switching back to a harness resumes the session that
   harness had before. It continues its own earlier conversation and sees none of what
   happened on other harnesses in between, so a return trip needs a handoff too.

### Transition Sequence
When switching harnesses on restart:
1. The runner calls `/prepare-harness-switch`: the agent is dropped from the active runner cache and the point where the old harness's record ends is noted.
2. The harness session records (`$MEIVA_HOME/harness/sessions/{agent_id}.{harness}.json`) are kept, so switching back to a harness resumes the conversation it had there.
3. The runner closes the old harness process.
4. In one transaction `agents_meta.harness` is updated and a new harness epoch is recorded (`agent_harness_epochs`: one row per stretch of an agent's life on one harness). The agent starts a turn on its new harness; the first note it reads is `[Harness switched from 'a' to 'b' by <who>]`, the command to read the previous epoch, and then your restart message.

### What the timeline shows after a switch
The agent's timeline (web UI, `GET /api/agents/{id}/timeline/v2`) stays continuous across
switches: scrolling back past a switch reaches the earlier harness's conversation, with one
small "Harness switch · <from> → <to>" item in the work block at the point of the switch. `meiva agents timeline` reads one page of the agent's recent conversation; pass the
returned `next_after_id` as `--after-id` to read the next page. Content availability
depends on the original checkpoint or the machine holding the CLI record.

## Introspection

Read the fleet and pending schedules through the CLI:

```bash
meiva agents ls --query <id>
meiva schedules ls
meiva schedules cancel <schedule_id>
```

`ls` reports each agent's node, harness and generation. The startup identity header
carries the current harness, model and non-empty reasoning effort. Use `schedules ls`
to inspect pending attempts; keep the returned schedule ID so you can cancel an
attempt before it fires.

## Command (user-level command)

A **command** is a `/name <natural language instruction>` — issued from the
frontend Composer or via `send_message` between peers. The receiving agent's host expands
it into the prompt the model actually sees; the model never sees the `/`-trigger
process, only the expanded text. Commands are addressable prompt functions —
agents can use `meiva.agents.send_message(peer, "/name ...")` to send a named
intent with a description.

Two sources:**built-in commands** (`commands/*.md` + `~/.meiva/commands/*.md` for
user overrides) and **plugin commands** (plugins carrying a `commands/` directory,
exposed as `/plugin.name`). Every active skill also gets a free eponymous command
(calling it points the agent at the skill's SKILL.md via `meiva.help(meiva.skills.<name>)`).

Create a command by placing a `<name>.md` file with optional frontmatter
(`description` + `instruction-hint`) and a fixed prompt template as the body. One
command accepts one argument — the free text after `/`.

Commands are **user-level** operations ("what should the agent do this
conversation"), distinct from the `meiva` CLI (ops-level, runs in shell, operates
the deployment itself).
## Schedules (time-based / condition-triggered persistent tasks)

Schedules declare an `at`, `cron`, or `every` trigger and a single-round Python
payload or agent wake message. The manager owns timing and recovery; payloads
exit after each round. Create and control them through `meiva.schedules`, the
`meiva schedules` CLI, or the frontend `/control/schedules` page.

Load `meiva.skills.meiva_guide.schedules` for trigger selection, owner lifecycle,
local state and verification. Releasing an agent cancels its unfinished schedules.
Use a system schedule when the work must continue independently.

## Config adjustment (modifying system configuration)

Meiva's config surface has three layers, each with its own adjustment path. Know
which layer you're touching before picking the tool.

### The three config layers

| Layer | What it controls | Where it lives |
|---|---|---|
| **Cluster / host config** | Model keys, DB URLs, service ports, timezone, feature flags — the `.env` fields. | `$MEIVA_HOME/.env` (gateway's for cluster fields; each host's for host fields) |
| **Agent per-agent config** | Per-agent overrides: model, skills, reasoning effort — the fields a spawn/restart overlay carries. | Passed at spawn as `config_overlay` fields, snapshotted into the agent row |
| **User settings** | Frontend display preferences (timeline density, theme, etc.) — per-user, synced across frontends. | `user_settings` DB table (TanStack Query + `useUserSettings`) |

### Adjustment paths by layer

#### Cluster / host config

The config verbs of the `meiva` CLI and the gateway's `GET/PUT /api/config` route
were retired with the legacy cluster lifecycle CLI; the agent host serves no config
route. Edit `$MEIVA_HOME/.env` on the host whose field it is, then restart the
process that reads it.

#### Agent per-agent config

Passed at spawn time — not edited on a running agent:

```python

# A model and its effort go together — model_id is an id from the live roster, see the models
# sub-skill; effort is one of that model's reasoning_effort_options (none for a model without any)
meiva.agents.spawn(prompt="...",
                 config_overlay={"llm_model": model_id, "reasoning_effort": "high"},
)

# A fresh spawn always names the model, including when attaching skills.
meiva.agents.spawn(
    prompt="...",
    config_overlay={
        "llm_model": model_id,
        "reasoning_effort": "high",
        "skills_to_inject_into_system_prompt": ["..."],
    },
)
```

The agent's model selection is stored on its row at spawn. Live settings
without per-agent overrides continue to follow cluster configuration.

To change an agent's model, harness or reasoning effort after spawn, run
`meiva agents configure <id> --model <model> [--harness <harness>] [--reasoning-effort <effort>]`;
it applies to subsequent turns.

#### User settings

User settings are frontend-only (display preferences, not cluster config).
Managed via the settings panel in the web UI; synced through TanStack Query
(`useUserSettings` hook, `user_settings` DB table). Not accessible from CLI or
SDK.
