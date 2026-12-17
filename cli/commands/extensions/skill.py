# meiva:note
# `meiva skill` subcommands — update and inspect the skills load dir.
#
# Every top-level directory of `$MEIVA_HOME/skills/` loads; there is no install registry. The
# sources of the built-in skills are `<repo>/meiva_builtins/skills/` and the built-in feature
# skill dirs (`cli/commands/extensions/skills_sync.py`).
#
# - `update [name ...]` — replace the load-dir copies of the checkout's built-in skills with their
#   sources (a differing local copy is replaced and reported).
# - `scan <name-or-path>` — run the supply-chain scan over a skill directory and print the report.

from __future__ import annotations

import sys
from pathlib import Path

from cli.commands.extensions.plans.source_binding import SourceBinding
from cli.commands.extensions.skill_tree import differing_paths, preserved_subpaths, tree_hash
from cli.commands.extensions.skills_sync import (
    Source,
    assert_repo_source_bound,
    copy_tree,
    iter_sources,
)


# meiva:note
# `meiva skill scan <name-or-path>` — print the supply-chain scan report for a skill directory
# under the load dir or anywhere on disk.
#
#     Exit code 2 on critical findings, so a caller can gate on it; 0 when only notices remain.
def cmd_skill_scan(target: str, *, home: Path) -> int:
    from base import paths
    from base.packages.skills import scan, scan_package

    root = Path(target)
    if not root.is_dir():
        root = paths.skills_dir(home) / target
    if not root.is_dir():
        print(
            f"[meiva skill scan] no directory at '{target}' nor {paths.skills_dir(home) / target}.",
            file=sys.stderr,
        )
        return 1
    findings = scan_package(root)
    print(f"[meiva skill scan] {root}")
    print(scan.render(findings, package=root.name))
    return 2 if scan.criticals(findings) else 0


def _selected_sources(repo: Path, names: list[str] | None) -> list[Source]:
    """The sources to sync: all of them, or the named ones (unknown names warn)."""
    sources, _conflicts = iter_sources(repo)
    if names:
        wanted = set(names)
        sources = [s for s in sources if s.name in wanted]
        for missing in sorted(wanted - {s.name for s in sources}):
            print(
                f"[meiva skill update] '{missing}' is not a built-in skill of this checkout.",
                file=sys.stderr,
            )
    return sources


# meiva:note
# `meiva skill update [name ...]` — bring the checkout's built-in skills into the load dir.
#
# Per skill: copy absent -> landed; copy matches the source -> up to date; copy differs -> replaced
# with the source and reported (a differing local copy is never kept; subtrees a local adapter
# protects with a `.preserved` marker ride along). `repo` is the checkout whose sources to sync
# from; `binding` says which home is the prod home and whether a worktree checkout may sync into
# it.
def cmd_skill_update(
    names: list[str] | None, *, repo: Path, binding: SourceBinding, home: Path
) -> int:
    from base import paths

    try:
        assert_repo_source_bound(repo, home, binding)
    except RuntimeError as e:
        print(f"[meiva skill update] {e}", file=sys.stderr)
        return 1

    skills_root = paths.skills_dir(home)
    skills_root.mkdir(parents=True, exist_ok=True)
    for s in _selected_sources(repo, names):
        dest = skills_root / s.name
        if not dest.exists():
            copy_tree(s.src, dest)
            print(f"[meiva skill update] landed '{s.name}' -> {dest}")
            continue
        skip = preserved_subpaths(dest)
        if tree_hash(dest, skip_subtrees=skip) == tree_hash(s.src):
            print(f"[meiva skill update] '{s.name}' up to date")
            continue
        differs = differing_paths(dest, s.src, skip_subtrees=skip)
        copy_tree(s.src, dest)
        print(f"[meiva skill update] updated '{s.name}' (local copy differed: {differs})")
    print("  active on the next skill scan; no restart needed.")
    return 0
