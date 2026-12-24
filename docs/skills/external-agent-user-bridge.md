# External harness skills

The host runs Claude Code, Codex and Antigravity as Meiva agents with their user-level provider
homes, and each of those CLIs reads skills only from its own directory. The host therefore
converges Meiva's built-in skills into those directories itself
(`meiva_meta_harness/agent_host/invocation/external/harness_skills.py`):

| Harness | Provider home | Skills directory |
|---|---|---|
| Claude Code | `~/.claude` | `~/.claude/skills/` |
| Codex | `~/.codex` | `~/.codex/skills/` |
| Antigravity (`agy`) | `~` | `~/.gemini/config/skills/` |

## When it runs

Only the account's installed Host writes these directories: its `MEIVA_HOME` is `~/.meiva` and its
code is not a development worktree (`is_prod_install` in `base/paths/home.py`). A Host with any
other `MEIVA_HOME`, such as a test or a preview, changes nothing in them, and its Agents read the
copies the installed Host wrote. The installed Host writes:

- On host startup, for every harness whose CLI directory (`~/.claude`, `~/.codex`, `~/.gemini`)
  exists. A machine without the CLI gets no directory.
- Whenever the host prepares an external harness for an agent (`provider_settings.harness_config`),
  for that harness's home.

The source is the host's own code tree: every `meiva_builtins/skills/<group>/<name>/` and every
skill under `meiva_builtins/features/<feature>/skills/`, named by its `SKILL.md` frontmatter
`name`. It is the same set the Host copies into its own `$MEIVA_HOME/skills/`
([Skill sources](skill-sources.md)), with the same code
(`meiva/support/packages/skills/builtin_copies.py`). The ownership rules below are for the external
directories; the Meiva home also backs up an edited copy and takes over no folder it did not write.

## Ownership

`<skills directory>/.meiva-skills.json` lists the entries Meiva owns and the digest of the copy
it wrote. Only those entries are written or removed:

- A built-in missing from the directory is copied in and recorded.
- An owned entry whose recorded digest differs from the source is replaced. Local edits to an
  owned copy do not survive a release that changes that skill.
- An owned entry that is no longer a built-in is removed.
- An entry Meiva does not own is left alone and logged as preserved: a symlink, or a
  directory whose `SKILL.md` names a different skill. The one exception is a real directory
  whose `SKILL.md` names the same built-in skill. That is a copy from before the manifest
  existed (an earlier converge or a hand-made copy), and the host takes it over.
- Entries with other names (the user's own skills, the CLI's `.system`, Claude's `synced`) are
  never read or written.

A replacement stages the full copy as `.<name>.meiva-new` and swaps it in with two renames, so a
crash leaves the old or the new copy. The next converge removes any leftover staging directory.

## Failure and manual fix

A converge failure (an unreadable manifest, a filesystem error) is logged by the host, and the
agent's harness still starts. To fix it, delete the named entry, or delete
`.meiva-skills.json` (the host then re-adopts every same-named copy), and restart the host.

## Not managed

- Other tools' homes that the retired user-guide bridge published into (`~/.gemini/skills`,
  `~/.gemini/antigravity-cli/skills`, `~/.cursor/skills`, `~/.dsh/skills`, `~/.qwen/skills`):
  their old `meiva-guide` copies still carry `.meiva-managed.json`. Nothing refreshes them, and
  removing them is a manual cleanup. The same applies to the old ledgers under
  `$MEIVA_HOME/configs/external-agent-skills/`.
- `~/.agents/skills`, which several tools share.
- Cloud clients (Claude Duet, ChatGPT), which have no skill directory.

## Key dependencies

- [Skill sources](skill-sources.md) — where Meiva's own runtime loads skills from
- [Project-local skills](project-local.md) — the repo's `.agents/skills/` family
- `meiva_builtins/skills/platform/meiva-guide/external-agents/references/supported-clients.md` — the evidence for each skills directory
