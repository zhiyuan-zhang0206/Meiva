# Migrating from OpenAI Codex CLI

Codex CLI is OpenAI's open-source coding-agent CLI: an interactive terminal UI,
one-shot `codex exec` runs, cloud tasks, and a GitHub Action. It reads
`AGENTS.md` for project context and is configured through `config.toml`.

> Snapshot as of August 2026, from the official docs. Codex moves fast — treat
> this page as a map, not a contract; confirm flags with `codex exec --help`
> and `codex --version` on the machine.

## Concept map

| Codex CLI | Meiva | Notes |
|---|---|---|
| `codex` interactive TUI | Agent dialog (`meiva.agents.spawn`) | |
| `codex exec "<task>"` | `meiva.shell.run` / `run_background` for command one-shots; spawn an agent for multi-step reasoning tasks | |
| `codex resume` | Hand off via workspace files; spawn a fresh agent with the handoff file's path | No conversation resume — the file is the memory. |
| `AGENTS.md` (also reads `.cursorrules`, `CLAUDE.md`) | Same file — Meiva surfaces AGENTS.md / CLAUDE.md along resolved paths | |
| `~/.codex/config.toml`, `.codex/config.toml` (`CODEX_HOME`) | `host.json` bootstrap, unit launch specs and the host credentials file for deployment settings; per-agent `config_overlay` for model / effort | |
| `approval_policy` (`untrusted` / `on-request` / `never`) | No approval-policy engine. Onboarding records the user's gates as the feedback kind memory; irreversible actions raise `meiva.ui.ask(...)` | |
| `sandbox_mode` (`read-only` / `workspace-write` / `danger-full-access`) | No sandbox modes. `execute_code` runs in the agent's process and `meiva.shell` on the bare host — for untrusted work, delegate to an agent on a disposable machine or a container you stand up | Choose the machine, not the sandbox mode. |
| MCP (`[mcp_servers]` in config.toml) | Same MCP standard; `meiva mcp` per machine | |
| Skills (`SKILL.md`) | Same standard — copy the skill directory into `$MEIVA_HOME/skills/` (`meiva skill scan` first) | |
| Project trust (`[projects."<abs>"] trust_level`) | N/A — agents run under your platform account; no per-project trust prompts | |
| Cloud tasks (`codex --cloud`) | Multi-machine cluster: `meiva.agents.spawn(..., machine="<name>", config_overlay=...)` | |
| GitHub Action | No equivalent shipped — Meiva's automation path is declarative schedules; CI stays CI, agents do the agentic work | |
| `codex login` | Platform auth — no per-agent ChatGPT/API login | |

The bridge works in both directions: each host's `/mcp` endpoint exposes the fleet as
an MCP server, so Codex can keep driving it (`codex mcp add`, same shape as Claude Code;
token setup: `docs/conventions/extensions/mcp-client-access.md`).

## Migration steps

1. **Port skills and MCP servers.** SKILL.md skills copy in directly
   (into `$MEIVA_HOME/skills/`); each `[mcp_servers.<name>]` entry re-registers on
   the machine that has the tools (`meiva mcp add`).
2. **Move AGENTS.md as-is** — Meiva reads the same file. Project-agnostic rules
   (how to work with you) go to the memory pool as the feedback kind.
3. **Translate config.toml.** Deployment-level settings → `host.json` bootstrap,
   unit launch specs and the host credentials file; per-agent `model` /
   `model_reasoning_effort` / provider choices → `config_overlay` at spawn.
   There is no `approval_policy` or
   `sandbox_mode` — record the intended behavior as onboarding gates instead.
4. **Rewrite one-shots.** `codex exec` calls become `meiva.shell.run` (plain
   commands) or a spawned agent (tasks that need judgment).
5. **Replace session resuming with handoffs.** `codex resume` has no analog;
   Send a handoff file to the next agent.

To carry over what past sessions already taught, follow
[importing history](import-history.md).

## Differences and pitfalls

- **No approval_policy / sandbox_mode dials.** Meiva's answer to dangerous work
  is placement, not sandbox flags: run untrusted or experimental work on a
  dedicated machine or container, and let agents ask before irreversible
  actions. There is no `danger-full-access` to turn off — the agent always
  runs with the process's own permissions on the host.
- **No per-project trust flow.** Codex asks you to trust a project once; Meiva
  agents run under your platform account from the start — scope them by
  prompt and workspace instead.
- **The unit of work differs.** Codex is one agent per terminal session; Meiva
  is a fleet — agents coordinating through messages, with a
  delegator who gathers results.
- **`config.toml` has no single equivalent.** Settings split across `host.json`,
  unit launch specs and the host credentials file (deployment), per-agent
  `config_overlay` (agent shape), and memory
  (behavioral rules). When in doubt where a setting goes, ask what it changes:
  the machine → `host.json`/launch spec/credentials, the agent →
  `config_overlay`, the behavior → memory.

## Sources

Official Codex docs, accessed 2026-08-12:

- https://developers.openai.com/codex/cli — install, commands, AGENTS.md, sandbox modes, approval policies, MCP, cloud
- https://developers.openai.com/codex/config-reference — config.toml reference
- https://github.com/openai/codex/blob/main/docs/config.md — config keys and locations (repo copy)

The runtime owns each SDK write identity and retains it across deterministic replay.
