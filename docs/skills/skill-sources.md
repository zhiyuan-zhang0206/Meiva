# Skill sources

`meiva.skills` has two sources, mounted in this order
(`meiva/support/packages/skills/skill_tree.py:scan_tree`):

1. **The skills folder, `$MEIVA_HOME/skills/`.** It holds the built-in skills, which
   the Host copies there, and the skills you add. Every top-level directory loads
   except a dot-prefixed one; there is no install registry and no enabled flag. Run
   `meiva skill scan <dir>` first for third-party content.
2. **Provider roots.** Project-local skill folders a feature contributes (the
   `meiva_code` feature's `.claude/skills`, `.agents/skills`, `.meiva/skills`
   of the working repo); see [Project-local skills](project-local.md).

The install directory is never scanned, so an agent is shown
`~/.meiva/skills/<name>/SKILL.md`, the same path from one release to the next. An
Antigravity agent is shown the full path, because its file tool refuses `~`.

## Built-in skills

Every Host copies the built-in skills of its own release into its home when it
starts, before it serves an Agent
(`meiva/support/packages/skills/builtin_copies.py`). `builtin_skill_dirs` lists them:
`<repo>/meiva_builtins/skills/<group>/<name>/` and
`<repo>/meiva_builtins/features/<f>/skills/` (a feature's skills folder is itself one
skill, as `memory` is, or holds one skill per child folder, as `fleet` does). Each
becomes one folder named by its SKILL.md; its nested skills stay inside it
(`meiva.skills.meiva_memory.consolidation`).

`$MEIVA_HOME/skills/.meiva-skills.json` names the folders Meiva wrote and the digest of
each. At every start the Host compares those folders with its release:

- A folder with the release's content is left as it is.
- Any other is replaced whole, never merged. After an upgrade or a rollback no file
  of the other version remains.
- A folder of a skill the release no longer has is removed.
- A folder that was edited in place is first copied to
  `$MEIVA_HOME/backups/skills/<name>-<time>/`, and the Host logs a warning with that
  path. `__pycache__`, `.DS_Store` and `.git` do not count as edits.
- A folder the manifest does not name is yours. It is never changed or removed.

A new copy is staged as `.<name>.meiva-new` and swapped in with two renames, so a
reader never opens half a skill. A Host that is killed or runs out of disk space
part-way leaves whole skills, and the next start finishes the work. One file lock
keeps two Hosts apart. A failure is logged as an error and the Host keeps serving.

On a home where no Host has started there is no manifest, and reading `meiva.skills`
raises `BuiltinSkillsNotInstalledError`, which says to start the Host once. A damaged
manifest raises the same error: delete it and the built-in folders, then restart the
Host. Commands that do not read skills are unaffected.

## Name collisions

- **Your folder has exactly a built-in's name.** Yours loads. The built-in is not
  installed, and every Host start logs a warning that names it. Rename or move your
  folder and restart the Host to get the built-in.
- **Your skill's name only folds to a built-in's** (`meiva_goal/` beside
  `meiva-goal/`). The built-in loads, and every scan logs a warning naming both folders.
- **Two of your skills have one name.** The first in folder order loads.
- A byte-identical SKILL.md is deduplicated rather than refused.
- Provider roots are later layers and override a same-named skill.

To list the folders in a home that have a built-in's name but are not Meiva's, look
for the warning `built-in skills missing from` in the Host log after a start.

## Going back to a release that read the install directory

Such a release loads its built-ins from its own code and treats every folder in
`$MEIVA_HOME/skills/` as a user skill. The copies are then skipped as duplicates, but
one that the older release does not have would load as if it were yours. After the
rollback, remove the copies. An edit made in one since the last Host start goes with it;
your own skills stay:

```bash
python3 - "$MEIVA_HOME/skills" <<'EOF'
import json, pathlib, shutil, sys

root = pathlib.Path(sys.argv[1])
manifest = root / ".meiva-skills.json"
for name in json.loads(manifest.read_text())["skills"]:
    shutil.rmtree(root / name, ignore_errors=True)
manifest.unlink()
EOF
```

**Not a source — the real `.agents/skills/` project skills.** The
repo-development workflow and Meiva-cluster-operations family (review-contribution,
meiva-self-development, ...) are not fleet-distributed (see
`docs/decisions/runtime/processes/shutdown/2026-08-20-stop-fleet-distributing-kernel-contributor-skills.md`).
They reach agents only through the project-local mount.

External harness homes are outside this contract. The Agent Host converges the
same built-in skills into the Claude Code, Codex and
Antigravity skill directories itself. See
[External harness skills](external-agent-user-bridge.md).
