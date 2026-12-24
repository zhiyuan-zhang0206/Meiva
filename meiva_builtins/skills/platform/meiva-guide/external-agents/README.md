# meiva-guide.external-agents skill — External agents, remote MCP clients and file handoff

## What it is

`meiva_builtins/skills/platform/meiva-guide/external-agents/` (`$MEIVA_HOME/skills/meiva-guide/external-agents/`) is the `meiva-guide` sub-skill for the two kinds of external agent: first-class harness agents that `agent-host` runs (`claude_code`, `codex`, `antigravity`), and remote MCP clients that join over `/mcp` (`antigravity`, `claude_code`, `claude_duet`, `codex`, `chatgpt`, `external_mcp`). It also owns the file handoff between a cloud personal agent and the cluster, harness availability diagnosis, and how `meiva-guide` is published into external client skill directories.

## Judgments carried

- **First-class harness agents, not terminal workers**: Claude Code, Codex, and Antigravity run as Meiva agents via `meiva.agents.spawn(..., config_overlay={"harness": ..., "llm_model": ..., "reasoning_effort": ...})` and switch harness on restart (`meiva agents configure <id> --model <model> --harness <harness>` changes the agent's runtime for subsequent turns, routed to the host that runs it). `agent-host` owns their turn lifecycle, mid-turn batch steering, checkpointing, and resume, and serves the full `meiva.*` SDK surface to their shell's `"$MEIVA_PYTHON"`. The host-local agent host runs them from node configuration with per-agent SQLite authority and no gateway, PostgreSQL, or Redis. Agents do not launch coding CLIs inside `meiva.shell.sessions` PTY terminals or coordinate through task/work files.
- **CLI sends are user chat only**: External coding sessions operating from a shell inspect live agents through the host's `meiva` CLI (`meiva agents ls`, `meiva agents timeline <id>`). `meiva agents send` takes only `--source user`, so it cannot keep external-agent turns distinct from human user turns, and an external agent does not send as the user. The HTTP API they must not call by hand lives under `/api/*`; `/api/node/*` is gone.
- **Remote MCP conversations use Meiva agent UUIDs**. The user provisions each conversation's UUID before it connects; the client supplies it as `caller` on every tool call that acts as the agent. Reuse that UUID on resume. Peer directory rows have `uuid`, `alias`, and `label` ([tool reference](references/external-mcp.md)).
- **Remote MCP channel alignment and semantic separation**: Remote clients reply to Meiva channels with `display_to_user` (optional `suggestions`) and `ask`/`close_question`/`list_open_questions`, keep the pinned checklist in `set_steps`, and use `send_message` strictly for agent-to-agent orchestration. `inbox_message` (`inbox.message_received` on MCP Events) is the only event a client can follow.
- **Cloud file handoff goes through Drive with a checked hash**: A cloud personal agent (Claude Duet, Dot) has no cluster filesystem, so files to or from it go through Google Drive, not `put_artifact`. The message carries the Drive file id, the path relative to `My Drive`, the exact byte size, and the SHA-256, plus `base_commit` and `target_branch` for a git patch. The cluster receiver copies the file from Google Drive for desktop, measures it, and acks the measured hash. A mismatch is rejected and resent. Same-machine agents use the local filesystem and Git.
- **Availability is three states, read on the target host**: `meiva harness status` probes the machine it runs on each time it is called, and a spawn is refused on the target host unless the harness is `available` there. Which state (`available` / `unavailable` / `unknown`) it reports decides the advice. The diagnosis order, the per-harness login checks, and the two macOS false alarms (a Keychain login read over SSH, an absent `~/.claude/.credentials.json`) live in `references/harness-availability.md`.

## Published copies

The installed Agent Host (`MEIVA_HOME` is `~/.meiva`) converges every built-in skill, this guide included, into the skill directory of each external harness it runs (Claude Code, Codex, Antigravity). It does this on startup and whenever it prepares a harness (`meiva_meta_harness/agent_host/invocation/external/harness_skills.py`), so a harness session can read the skills without the Meiva checkout. Cloud clients (Claude Duet, ChatGPT) have no skill directory and get no copy. `references/supported-clients.md` lists those directories with their evidence, the duplicate visibility, and the homes left out.

## Key dependencies

- `meiva_builtins/skills/README.md` — full skills catalog
- `meiva_builtins/skills/platform/meiva-guide/agents/SKILL.md` — agent lifecycle verbs, config overlays, and harness switching / handoff contract
- `base/api_contracts/agent_contract.py` — the `Harness` values `agent-host` can run
- `meiva_meta_harness/browser_http/external_mcp/` — the `/mcp` protocol, tool schemas, OAuth, and event hub
- `meiva_meta_harness/agent_host/invocation/host_runtime/` — the host-local agent host and its SQLite `host_db`
- `meiva_meta_harness/domain/birth/harness.py` — harness availability probe and status model
- `meiva_meta_harness/agent_host/invocation/external/harness_skills.py` — the host's built-in skill convergence into its own home and the harness homes
