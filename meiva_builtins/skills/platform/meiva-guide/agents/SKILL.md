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
  `list_agents(query=...)` to find agents by label, alias, or UUID. Its rows show
  the same three fields for every peer.
- **From a shell (human operator or external coding agent):** use the host's
  `meiva` CLI (`meiva agents ls`, `meiva agents timeline <agent_id> [--limit N] [--after CURSOR]`,
  and `meiva agents send <agent_id> "<content>" --new-operation`).
  - `send` carries operator chat only: `--source` accepts only `user` (the default).
  - A new send needs `--new-operation`, which prints its retry key; after a lost
    response, repeat the send with `--client-message-id KEY` instead.
  - Never craft raw HTTP requests against host endpoints using local
    secrets; always go through `meiva agents send` so provenance and idempotency
    contracts hold.

Each agent can have a **label** (`meiva.agents.spawn(..., label=...)`) — a
human-readable role/name that persists once set; it is also stated in the
agent's own agent-ID context note at each window establishment. The operator
relabels an agent with `meiva agents label <agent_id> "<text>"` (`""` clears
it); `meiva agents ls`, the web roster, `list_agents`, timeline sender names and
the agent's own ID note show the new label. A Meiva agent
does not relabel itself or others.

SDK reference: `meiva.agents` (`spawn` / `send_message` / `interrupt` /
`get_status` / `get_last_message` / `list_agents`).

## Switching harnesses

Use the vendor harness that can use your subscription. A switch lets the same agent
continue when a quota runs out or when a different model, tool, or skill fits the work.
Its UUID, workspace, current steps, and open questions follow it.

- **As the agent**, call
  `meiva.self.restart(letter, config_overlay={"harness": "codex", "llm_model": "gpt-6.3-astra"})`.
  Choose the model and optional `reasoning_effort` for the target harness. End your turn
  normally once the Host accepts the request. The Host applies the switch before taking
  the next inbox item.
- **As the operator**, use
  `meiva agents configure <agent_id> --harness codex --model gpt-6.3-astra --message "$letter"`.
  The operator command requires an idle agent. Use `--clear` to restore the birth profile.

Write the letter like a compact summary. Include the goal, current state, decisions and
why, completed work, next steps, and files and IDs that matter. Include what is waiting,
who will wake the agent, and where to resume. The first input carries the letter verbatim
(up to 64 KiB of UTF-8), followed by an MMH note with the previous harness and reason,
current steps, open questions, recent human-visible excerpts, and pending inbox count.
For a switch without a letter, the MMH note still arrives.

The successor uses its own harness conversation. A returning harness continues its
previous session. Read the agent's cross-harness timeline with `meiva.self.timeline()`
and the returned cursors, or use `meiva agents timeline <agent_id>` as an operator.

## Introspection

Read the fleet and pending schedules through the CLI:

```bash
meiva agents ls --query <id>
meiva schedules ls
meiva schedules stop <schedule_key>
```

`ls` reports each agent's node and harness. The startup identity header
carries the current harness, model and non-empty reasoning effort. Use `schedules ls`
to inspect pending attempts; keep the returned schedule key so you can stop an
attempt before it fires.

## Command (user-level command)

A **command** is a `/name <natural language instruction>` — issued from the
frontend Composer or via `send_message` between peers. The receiving agent's host expands
it into the prompt the model actually sees; the model never sees the `/`-trigger
process, only the expanded text. Commands are addressable prompt functions —
agents can use `meiva.agents.send_message(peer, "/name ...")` to send a named
intent with a description.

Two sources:**built-in commands** (`commands/*.md` + `~/.meiva/commands/*.md` for
user overrides) and **skill commands** (skills carrying a `commands/` directory,
exposed under the skill's namespace). Every active skill also gets a free eponymous command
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

Load `meiva.skills.meiva_guide.schedules` for trigger selection, lifecycle,
local state and verification. Releasing an agent cancels its unfinished schedules.
Use a system schedule when the work must continue independently.

## Config adjustment (modifying system configuration)

Meiva's config surface has two layers, each with its own adjustment path. Know
which layer you're touching before picking the tool.

### The two config layers

| Layer | What it controls | Where it lives |
|---|---|---|
| **Host config** | The host's node configuration. | `~/.meiva/host/host.json` |
| **Agent per-agent config** | Per-agent overrides: model, skills, reasoning effort — the fields a spawn/restart overlay carries. | Passed at spawn as `config_overlay` fields, snapshotted into the agent's `agent.db` |

### Adjustment paths by layer

#### Host config

The agent host serves no config route. Edit `~/.meiva/host/host.json` on the host
whose field it is, then restart the host by activating a release
(`python -m scripts.host_ops.host_deploy host activate`, see the ops sub-skill).
The Agent list, routes, `agent_numbering` and aliases are not in a bootstrap-only `host.json`:
they live in `state/host.db`, and a roster key in such a file fails the boot.
`services/agent_runner/agent_host/lifecycle/docs/host-registry.md` in the source checkout
describes the registry.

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

The agent's model selection is stored in its `agent.db` at spawn. Live settings
without per-agent overrides continue to follow host configuration.

To change an agent's model, harness or reasoning effort after spawn, run
`meiva agents configure <id> --model <model> [--harness <harness>] [--reasoning-effort <effort>]`;
it applies to subsequent turns.
