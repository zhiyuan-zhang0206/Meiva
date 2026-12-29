# meiva:note
# The shell that scans skill roots and mounts what they hold: it takes the entries of each root from
# the mtime-cached `SkillIndex` and hands them to `SkillIndexBuilder`, which decides what is
# mounted, in what namespace and which of two colliding skills loads.

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from base.packages.skills.indexing.builtin_copies import installed_builtins
from base.packages.skills.indexing.index import SkillIndex
from base.packages.skills.indexing.tree_builder import SkillIndexBuilder
from base.packages.skills.tree import Skill, Tree, flatten
from base.paths import skills_dir


# meiva:note
# `skills_root` holds the built-in skills a Host copied there and the user's own, as one layer. The
# built-ins mount first, so a user skill elsewhere in the folder that takes a built-in's name is
# skipped with a warning (a byte-identical SKILL.md is deduplicated silently).
# Each provider root is a later layer and overrides.
# meiva:link meiva/skills/README.md
def scan_tree(
    skills_root: Path, provider_roots: Sequence[Path], *, show: Callable[[Path], str]
) -> Tree:
    builtins = installed_builtins(skills_root)
    builder = SkillIndexBuilder(show)
    entries = SkillIndex.cached([skills_root]).entries
    builder.mount(skills_root, sorted(entries, key=lambda e: not (e.rel and e.rel[0] in builtins)))
    for root in provider_roots:
        builder.new_layer()
        builder.mount(root, SkillIndex.cached([root]).entries)
    return builder.tree


# meiva:link meiva/skills/README.md
def skills_in(roots: list[Path], *, show: Callable[[Path], str]) -> list[Skill]:
    builder = SkillIndexBuilder(show)
    for root in roots:
        builder.new_layer()
        builder.mount(root, SkillIndex.cached([root]).entries)
    return flatten(builder.tree)


def scan_under(
    home: Path,
    *,
    workspace: Path | None,
    provider_roots: Sequence[Path],
    show: Callable[[Path], str],
) -> Tree:
    """Scan home skills, then workspace skills and the supplied provider roots."""
    home_skills = skills_dir(home)
    roots = list(provider_roots)
    if workspace is not None:
        agent_skills = skills_dir(workspace)
        if agent_skills != home_skills:
            roots.insert(0, agent_skills)
    return scan_tree(home_skills, roots, show=show)


def names_under(
    home: Path,
    *,
    workspace: Path | None = None,
    provider_roots: Sequence[Path],
    show: Callable[[Path], str],
) -> list[Skill]:
    """List skills using the same layer order as the Agent SDK tree."""
    return flatten(
        scan_under(
            home,
            workspace=workspace,
            provider_roots=provider_roots,
            show=show,
        )
    )
