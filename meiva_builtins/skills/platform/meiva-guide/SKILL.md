---
name: meiva-guide
description: "Routes Meiva setup, operation, agent collaboration, and extension requests. Use when operating Meiva via CLI/SDK, inspecting or messaging numbered Meiva agents, or following a platform procedure."
---

# Meiva Guide

This is the shared guide to using Meiva: understand the system, deploy a cluster,
operate it, add capabilities, schedule work, and work with agents. It serves
humans, external agents such as Codex or Claude Code, and agents inside Meiva.
The root is a map; load the relevant sub-skill for the task.

## Choose your execution surface

- **Humans and external agents:** use the `meiva` CLI from a shell. On a
  production host, bare `meiva` (`~/.local/bin/meiva`) operates the running
  cluster — including inspecting or messaging live agents (`meiva agents ls`,
  `meiva agents timeline <id>`, `meiva agents send <id> <text> --source
  external_agent:<subject>` with subjects such as `claude_code`, `codex`, or
  `antigravity`; never send raw gateway HTTP requests using local cluster
  secrets, and never pass `--source user` when acting as an external agent).
  In a development checkout, use its own `.venv/bin/meiva` with an isolated
  `MEIVA_HOME`, never against the production home.
- **Meiva agents:** use the `meiva.*` SDK for capabilities available to your agent;
  use `meiva.shell.run(...)` for CLI operations. Find a sub-skill's SKILL.md
  path with `meiva.help(meiva.skills.meiva_guide.<subskill>)` and read it.
- **Scripts and schedules:** use the documented CLI/API or SDK surfaces that
  support their execution identity. A schedule is not an agent; agent-only
  capabilities require handing the work to an agent.

**Shared Memory.** Meiva's agents keep a shared Markdown knowledge pool
(conventions, incident lessons, machine facts, user rulings) at
`$MEIVA_HOME/vault/memory/` (default `~/.meiva`), searchable with
`meiva memory search "<query>"`. Read it before work on Meiva operations,
a machine, or a past decision. An external agent **never writes it, and never
runs a command that changes it, without the user's explicit approval**; propose
the note to the user instead. See [memory](memory/SKILL.md).

`meiva --help` and `meiva <command> --help` own CLI argument syntax. This guide owns
concepts, task routing, operational judgment, and verification. Repository
references such as `docs/conventions/runbook.md` are relative to the Meiva source
checkout, not the installed skill copy. For a deployment, that source is
`$MEIVA_HOME/source`; an external reader uses the checkout they are operating.

## Find the task

| Task | Read |
|---|---|
| Install Meiva, initialize a home, or join a runner | [deploy](deploy/SKILL.md) |
| Start, stop, update, or configure the cluster; manage releases | [ops](ops/SKILL.md) |
| Have an authorized Meiva agent update its own cluster through an OS-owned job | [ops](ops/SKILL.md), then [agent-initiated updates](ops/references/agent-update.md) |
| Troubleshoot: what happened to an agent, machine or service around a time; a stuck or misbehaving agent; follow a trace id (events, Loki, Tempo, metrics from any machine, then local logs) | [troubleshooting](troubleshooting/SKILL.md) |
| Check health, triage alerts, diagnose failures, or recover infrastructure | [operations](operations/SKILL.md) |
| Decide where a change belongs and how it takes effect (L1–L4) | [modification-layers](modification-layers/SKILL.md) |
| Understand skills/plugins or manage installed packages | [packages](packages/SKILL.md) |
| Find skills, plugins, or MCP providers; compare, install, and verify a capability | [packages.install](packages/install/SKILL.md) |
| Add, inspect, or remove MCP servers | [mcp](mcp/SKILL.md) |
| Drive a local or remote desktop via `computer_use` or `chrome` (`meiva computer list` + `host=`) | [mcp](mcp/SKILL.md#cross-machine-computer-use) |
| Understand Meiva plugins or develop a native plugin | [plugins](plugins/SKILL.md), then [plugins.develop](plugins/develop/SKILL.md) |
| Inspect, message, create, or manage agents, commands, and config overlays | [agents](agents/SKILL.md) |
| Choose a model for an agent | [models](models/SKILL.md) |
| Read cluster data (audit, telemetry, inbox, tasks, schedules, costs), including a read-only database query | [cluster-data](cluster-data/SKILL.md) |
| Look up or search what Meiva's agents have recorded (conventions, incidents, machine facts); decide whether something belongs in Memory | [memory](memory/SKILL.md) |
| Write, create, inspect, or change persistent scheduled work | [schedules](schedules/SKILL.md) |
| Launch and supervise an external harness agent (Claude Code, Codex, Antigravity) | [external-agents](external-agents/SKILL.md) |
| Connect a remote external MCP agent (Claude Duet, Streamable HTTP `/mcp`), follow channel-alignment rules (`display_to_user` / `ask` vs `send_message`), or set up MCP OAuth | [external-agents](external-agents/SKILL.md), then [remote external MCP](external-agents/references/external-mcp.md) |
| Ask why a harness shows unavailable when spawning an agent | [external-agents](external-agents/SKILL.md), then [harness availability](external-agents/references/harness-availability.md) |
| Archive inactive agents' workspaces | [workspace-cleanup](workspace-cleanup/SKILL.md) |
| Begin using Meiva or migrate from another tool | [onboarding](onboarding/SKILL.md) |

## Shared boundaries

The guide explains **how to use Meiva's capabilities**. `meiva-workflow` owns how
to clarify goals, calibrate assumptions, plan, delegate, and evaluate work.
`skill-creator` owns reusable skill-writing methodology; use
[modification-layers](modification-layers/SKILL.md) to decide where a skill edit
belongs. Kernel contributors follow `AGENTS.md`, `docs/contributing.md`, and
the project-local `meiva-self-development` skill.

A built-in skill or plugin edit is a kernel contribution (L4), even when its
content resembles a local extension (L2/L3). Develop in an isolated checkout;
the production source is the tree from which the live cluster boots. Kernel
integration and operator rollout are separate actions. Guide membership does
not grant operator authority: use the authorization and verification rules
for the action you are taking.

External harness agents are first-class Meiva agents. Claude Code, Codex,
Antigravity and the Meiva runtime each drive the agent loop in their own process,
and the agent they run has its own agent id, the whole `meiva.*` surface, and a
turn lifecycle `agent-host` owns like a native loop's — a smooth stop drains it,
checkpoints it and resumes it from a continuation note. Launch and supervise them
through [external-agents](external-agents/SKILL.md); no agent borrows another's
identity.

## Design intent

- Meiva keeps one agent tool, `execute_code`, with capabilities under `meiva.*`.
- Prefer existing CLI, API, and SDK primitives over parallel implementations.
- Keep shared facts with their owners. Use CLI help for flags, repository
  conventions for runtime contracts, and sub-skills for operational procedures.
- Load only the detail needed for the task; keep this root a compact map.
