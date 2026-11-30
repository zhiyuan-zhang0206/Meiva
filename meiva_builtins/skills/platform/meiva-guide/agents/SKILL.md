---
name: agents
description: "Manages and communicates with Meiva agents and configuration overlays. Use when listing, reading timelines, messaging, spawning, restarting, stopping, or configuring agents."
---

# Agent-Level Concepts

This sub-skill covers the concepts that live at the agent layer: agents
themselves, commands, and schedules.

## Agents (running AI process)

An **agent** is a running AI process — you are one. The lifecycle verbs:

- `spawn` — start a brand-new agent.
- `fork_from` — copy another agent's conversation state into a new one.
- `terminate` — end an agent (`meiva.self.terminate(message=...)` for yourself,
  `meiva.agents.terminate(id, message=..., force=...)` for another agent, or
  `meiva agents terminate <id> --message ...`). Default finishes the current
  turn first; `force=True` requests interruption when a clean stop cannot
  progress (`enqueued` confirms acceptance, not exit or completion of owned
  work). When an agent transitions to `terminated` (self-termination, peer
  termination, human/CLI termination, or `corpse_reaper` crash reap), Meiva
  records the optional `message` on the terminated agent itself (without
  waking it) and automatically delivers an `agent_terminated` system note
  carrying `#id`, `label`, initiator, and `message` to its **nearest living
  birth ancestor** (skipping dead ancestors). Anti-echo: if the caller itself
  is that exact nearest living ancestor (for example a parent directly calling
  `meiva.agents.terminate(child)`), the ancestor notification is skipped so the
  parent is not woken by its own action.
- `restart` — finish current turn, then restart as a fresh process under the
  same `agent_id` (mandatory `message` explaining the restart reason; optional
  `config_overlay` to change model, effort, or switch harness; a harness switch
  shares no conversation, so the `message` must carry the handoff, see
  [Switching Harnesses](#switching-harnesses--handoff-process)).
- `interrupt` — stop the agent's running turn now so it reads your message
  (`meiva.agents.interrupt(agent_id, message)`, `meiva agents interrupt <id> -m "..." --source ...`).
  The mandatory `message` is your reason: the agent is told its turn was
  interrupted by you and then receives the message as a chat from you. The agent
  stays alive; its background work and shell sessions keep running. Use
  `send_message` when you do not need the running turn to stop.
- `hide` / `unhide` — change whether the agent appears in the user's sidebar
  (`meiva.agents.hide(id)`, `meiva.agents.unhide(id)` or `meiva agents hide|unhide <id>`).
  A human contacting the agent can make it visible again.
- `release` — an operator recovery command (`meiva agents release <id> [--hide]
  [--message TEXT] [--source SOURCE]`). It stops the current turn, closes the
  resident harness and owned shells, and cancels schedules with the owner-exit
  cancellation policy. The agent stays idling with its history and workspace.
  A later message can start a new turn. The optional message is read on that turn.
- `resurrect` — wake a `terminated` agent with its full conversation state
  intact (must include a `prompt` telling it why it was woken).
- `transfer` (CLI only: `meiva agents transfer <id> --to <machine> --operation-key KEY --message "..."`
  or `--no-message`) — move an `idling` or `terminated` native agent and its
  workspace directory to another machine. Immediate transfers require a quiescent
  target; use `--at` below to schedule a future attempt, including for yourself.

State machine: `idling (unclaimed) → running ⇄ idling → terminated`.

Agent-to-agent and external-to-agent communication:

- **Inside a Meiva agent (SDK):** `meiva.agents.send_message(agent_id, content)` —
  pure INSERT, no status check, no wait, no delivery receipt. If the target is
  `terminated`, it is auto-resurrected to handle the message. Use
  `get_neighbors` to see which agents are most closely tied to you (ties form on
  spawn/fork/resurrect/send_message and decay over time), and `get_ancestors`
  to see the spawn chain above an agent (who spawned whom, nearest first —
  the responsibility-attribution read).
- **From a shell (human operator or external coding agent):** use the host's
  `meiva` CLI (`meiva agents ls`, `meiva agents timeline <agent_id> [--limit N]`,
  and `meiva agents send <agent_id> "<content>" --source <provenance>`).
  `--source` is required and declares who is speaking:
  - External coding agents pass `--source external_agent:<subject>[:<instance>]`
    (for example `external_agent:claude_code`, `external_agent:codex:run-1`, or
    `external_agent:antigravity`), keeping external-agent turns distinct from
    the human operator on the target agent's timeline.
  - Pass `--source user` only when acting directly as the human operator.
  - Never craft raw HTTP requests against gateway endpoints using local cluster
    secrets; always go through `meiva agents send` so provenance and idempotency
    contracts hold.

Each agent can have a **label** (`meiva.self.set_label`) — a
human-readable role/name that persists once set; it is also stated in the
agent's own agent-ID context note at each window establishment.

SDK reference: `meiva.agents` (`spawn` / `terminate` / `restart` / `interrupt` / `resurrect` /
`send_message` / `list_agents` / `list_machines` / `get_neighbors` /
`get_ancestors` / `commands` / `get_last_message`).

## Switching Harnesses & Handoff Process

An agent's harness (the runtime loop it runs on: `meiva`, `claude_code`, `codex`,
`antigravity`) can be switched bidirectionally (`meiva` <-> external,
or external <-> external) via `restart` with a config overlay. A new agent picks its
harness the same way: `meiva.agents.spawn(..., config_overlay={"harness": "codex", "llm_model": "<model>", "reasoning_effort": "<effort>"})`
(`spawn` has no separate `harness` argument).

**Read this before your first switch: a harness switch shares no conversation.**
The new harness starts with its own history and cannot see anything said or done
before the switch: not your messages, not the user's, not your tool results. Meiva
does not replay, summarize or forward the old conversation. The `message` of the
restart call is the only handoff, and it arrives as the first note on the new harness.
Write the handoff yourself, in that message. If it is longer than a few paragraphs,
write it to a file first and point to the path in the message. The same holds for
every entry point below. The web UI's Restart is a plain restart on the same harness; a
switch is started only from the agent itself, the CLI, the SDK or the REST API.

- **SDK**: `meiva.agents.restart(agent_id, message="<handoff or path>", config_overlay={"harness": "codex", "llm_model": "<model>", "reasoning_effort": "<effort>"})`
- **CLI**: `meiva agents restart <agent_id> -m "<handoff or path>" --config '{"harness": "codex", "llm_model": "<model>", "reasoning_effort": "<effort>"}'`
- **Gateway REST API**: `POST /api/agents/{agent_id}/restart` with body `{"message": "<handoff or path>", "config_overlay": {"harness": "...", "llm_model": "<model>", "reasoning_effort": "<effort>"}}`
- **From the agent itself** (on any harness): `print(meiva.self.restart("<handoff or path>", config_overlay={"harness": "codex", "llm_model": "<model>", "reasoning_effort": "<effort>"}))`.
  The request is validated
  like any restart (a refusal raises at once), recorded, and applied when the current turn
  ends, never during it. On the native harness the call ends your execution; on an external
  harness it returns a receipt and you end the turn yourself. Your message arrives as the
  first note on the new harness.

### Preconditions, Invariants & Handoff Process
1. **Agent State**: The agent must be in `idling` or `terminated` status. A running
   agent will be rejected with `409 Conflict` (the agent's own `meiva.self.restart`
   waits for its turn to end instead). Scheduled `--at` submissions accept running
   targets and check for quiescence once when the schedule fires.
2. **Mandatory Message**: `message` is mandatory across all restart calls (minimum
   1 non-whitespace character). For a harness switch it is also the handoff (item 4).
3. **Model Compatibility**: A harness switch must name the target harness's `llm_model`
   and, when that model has effort options, its `reasoning_effort` in the overlay; the
   previous harness's model and effort never carry over. Changing `llm_model` on the same
   harness likewise requires naming `reasoning_effort` (a model without effort options takes none).
4. **Handoff in the message**: The restart `message` is the only thing the new harness
   receives from the old one, so put what it needs to continue in it: the goal and current
   state, what is done and what is next, open decisions and pitfalls, and where things are
   (repo paths, branches, worktrees, ids of agents you wait on). When that is more than a
   few paragraphs, write a handoff file in the agent's workspace (`HANDOFF.md`: workspace
   layout, git branches and active worktree paths, active investigations, key invariants,
   optionally a git bundle or archive when switching machines) and make the message a short
   summary plus its absolute path, for example
   `"Switching to codex. Goal: finish the migration PR. State: tests green, review pending. Read /home/me/.meiva/workspaces/42/HANDOFF.md before anything else."`
   The new harness has the files, memory, agents and schedules you had, not your conversation.
   A switch without a handoff starts cold.
5. **Session records are kept**: Switching back to a harness resumes the session that
   harness had before. It continues its own earlier conversation and sees none of what
   happened on other harnesses in between, so a return trip needs a handoff too.

### Transition Sequence
When switching harnesses on restart:
1. The runner calls `/prepare-harness-switch`: the agent is dropped from the active runner cache and the point where the old harness's record ends is noted.
2. The harness session records (`$MEIVA_HOME/harness/sessions/{agent_id}.{harness}.json`) are kept, so switching back to a harness resumes the conversation it had there.
3. If `idling`, the agent is cleanly terminated.
4. In one transaction `agents_meta.harness` is updated and a new harness epoch is recorded (`agent_harness_epochs`: one row per stretch of an agent's life on one harness). The agent is resurrected on its new harness; the first note it reads is `[Harness switched from 'a' to 'b' by <who>]`, a reminder that nothing said before the switch is visible, and then your restart message.

### What the timeline shows after a switch
The agent's timeline (web UI, `GET /api/agents/{id}/timeline`) stays continuous across
switches: scrolling back past a switch reaches the earlier harness's conversation, with one
small "Switched harness" item in the work block at the point of the switch. That is a view
for people. The agent on the new harness still cannot read the old conversation, so do not
write "as discussed above" in a handoff. An earlier harness's history that cannot be read
(machine offline, CLI record cleaned up) is left out of the timeline and the rest still loads.

## Introspection

Read your effective runtime selection and stored overrides through the CLI:

```bash
meiva agents get <id>
meiva agents get <id> --json
meiva agents inbox <id> --full
meiva schedules ls
meiva schedules cancel <schedule_id>
```

`get` reports `harness`, effective `llm_model`, `reasoning_effort`, and the stored
`config_overlay`. Effective model and effort include birth pins and model defaults;
the overlay is the explicit override map. Model projections can be unknown when
the catalog is unavailable. The startup identity header carries the current harness,
model and non-empty reasoning effort too. No new Python SDK query is needed.
Use `inbox` to read lifecycle notices and `schedules ls` to inspect pending attempts;
keep the returned schedule ID so you can cancel an attempt before it fires.

### Scheduled transfer and restart

**Availability:** These `--at` examples require deployment of the companion
scheduled agent lifecycle implementation (PR B). Check the deployed
`meiva agents transfer --help` and `meiva agents restart --help` for `--at`
before using them.

```bash
meiva agents transfer <id> --to <machine> --operation-key <key> --message "Move after this turn" --at +60s --source agent:<caller_id>
meiva agents restart <id> -m "Switch after this turn; handoff: <path>" --config '{"harness": "codex", "llm_model": "<model>", "reasoning_effort": "<effort>"}' --at +60s --source agent:<caller_id>
```

`--at` accepts relative times such as `+60s` / `+10m` or an ISO-8601 timestamp,
and requires explicit `--source`. Immediate calls retain their existing behavior.
Submission validates non-status prerequisites and returns `schedule_id` and `run_at`.
For transfer, retain the key before sending and reuse it with the original options to recover the receipt.
At that time, the operation makes one attempt and requires `idling` or `terminated`;
a still-running target causes failure and an outcome notice so the actors can coordinate.

For yourself, write the handoff, submit with `--source agent:<your_id>`, and finish
your turn before `run_at`. Submission sends no waking message to yourself. For a
peer, a running target receives a heads-up to wrap up; sleeping targets stay asleep
until a successful operation. Agent callers receive the outcome; running targets
also receive a refusal notice if they were still busy. Inspect or cancel the
schedule using the commands above when plans change.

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
local state and verification. Agent-owned work cancels on owner termination by
default; choose `on_owner_terminate="keep"` when it must continue independently.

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

| Path | Command / URL | Notes |
|---|---|---|
| **CLI** | `meiva config get [KEY] [--machine M]` | Read all or one field |
| | `meiva config set KEY=VALUE [...] [--machine M]` | Write; restart hint printed |
| | `meiva config unset KEY [...] [--machine M]` | Revert to default |
| **REST API** | `GET/PUT /api/config[?machine=M]` | Same surface the CLI uses; reducer semantics (absent key = left untouched, null = unset) |
| **Frontend** | `/control/config` | Machine selector + capability sections; bool toggles, text edits, sensitive-field masking |
| **Direct .env edit** | Edit `$MEIVA_HOME/.env` then restart | Last resort; prefer `meiva config set` which validates + routes correctly |

`--machine` targets a remote agent-runner's host fields; omit for the
cluster/gateway view.

#### Agent per-agent config

Passed at spawn time — not edited on a running agent:

```python

# A model and its effort go together — model_id is an id from the live roster, see the models
# sub-skill; effort is one of that model's reasoning_effort_options (none for a model without any)
meiva.agents.spawn(prompt="...",
                 config_overlay={"llm_model": model_id, "reasoning_effort": "high"},
)

# Omit both to inherit the spawning agent's own model and effort; every key must be a per_agent field
meiva.agents.spawn(prompt="...", config_overlay={"skills_to_inject_into_system_prompt": ["..."]})
```

Per-agent config is snapshotted into the agent row at spawn; a later
cluster-default change does not affect agents already spawned.

To change an agent's config after spawn: restart it with a new `config_overlay`
(`meiva.agents.restart(agent_id, message=...)` in SDK, or
`meiva agents restart <id> --message "..."` in CLI —
the restart path accepts a config_overlay).

#### User settings

User settings are frontend-only (display preferences, not cluster config).
Managed via the settings panel in the web UI; synced through TanStack Query
(`useUserSettings` hook, `user_settings` DB table). Not accessible from CLI or
SDK.
