# Harness skill directories the host converges into

The Agent Host converges Meiva's built-in skills into the user-level skill directory of each
external harness it runs (`meiva_meta_harness/agent_host/invocation/external/harness_skills.py`;
ownership and failure rules in `docs/skills/external-agent-user-bridge.md`). This page is
the evidence for those directories. When a CLI changes its layout, change `_SKILLS_SUBPATH` and
this table together.

| Harness | Program | Skills directory | Evidence | Verify |
|---|---|---|---|---|
| Claude Code | `claude` | `~/.claude/skills/` | `SKILL.md` loader in the `claude` binary | in-session skill listing |
| Codex | `codex` | `~/.codex/skills/` | `codex` 0.157.1: `$CODEX_HOME/skills`, `app-server/src/skills_watcher.rs`; also reads `~/.agents/skills` | the skill roots table in a session's instructions |
| Antigravity | `agy` | `~/.gemini/config/skills/` | the `agy` binary's own help text names `~/.gemini/config/skills/<name>/` (Dec 2026 build); the App and IDE read the same directory | `/skills` in the `agy` TUI |

Only the account's installed Host writes these directories; a Host with another `MEIVA_HOME`
leaves them alone. The directory is written only when the CLI's own directory (`~/.claude`, `~/.codex`,
`~/.gemini`) exists. Each skills directory carries `.meiva-skills.json`, the list of entries
Meiva owns. Every other entry belongs to the user or the CLI.

## Visibility

Some tools read their neighbours' directories (Cursor reads `~/.claude/skills` and
`~/.codex/skills`; Codex, Gemini CLI and Qwen read `~/.agents/skills`), so a skill can be visible
twice on one machine. Every copy comes from the same host release, so either one gives the same
instruction. Meiva does not write `~/.agents/skills`.

## Not converged

- Gemini CLI, Qwen Code, Cursor Agent and DeepSeek Harness are not harnesses the host runs. Copies
  of `meiva-guide` that the retired user-guide bridge left in their homes carry
  `.meiva-managed.json`, and nothing refreshes them.
- Antigravity's legacy `~/.gemini/antigravity/skills/` and the older
  `~/.gemini/antigravity-cli/skills/`.
- Cloud clients (Claude Duet, ChatGPT) have no skill directory. They reach Meiva only over `/mcp`.
