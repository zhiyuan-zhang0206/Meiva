# meiva:note
# The shell that scans skill roots and mounts what they hold: it takes the entries of each root from
# the mtime-cached `SkillIndex` and hands them to `SkillIndexBuilder`, which decides what is
# mounted, in what namespace and which of two colliding skills loads.

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from base.packages.skills.tree import Skill, Tree, flatten
from meiva.support.packages.skills.index import SkillIndex
from meiva.support.packages.skills.tree_builder import SkillIndexBuilder


def builtin_skill_dirs(repo: Path) -> list[Path]:
    """Every built-in skill folder the code tree `repo` ships, the one source of built-in skills.

    `meiva_builtins/skills/<group>/<name>/` and `meiva_builtins/features/<f>/skills/` (a feature's
    skills folder is itself one skill, or holds one skill per child folder). Each folder is one
    skill named by its own SKILL.md; its nested skills travel with it.
    """
    builtins = repo / "meiva_builtins"
    dirs = [d.parent for d in sorted((builtins / "skills").glob("*/*/SKILL.md"))]
    for root in sorted((builtins / "features").glob("*/skills")):
        if (root / "SKILL.md").is_file():
            dirs.append(root)
        else:
            dirs.extend(d.parent for d in sorted(root.glob("*/SKILL.md")))
    return dirs


# meiva:note
# The built-in skill folders and the user's skills folder are one layer: a user skill that takes a
# built-in's name is skipped with a warning (a byte-identical SKILL.md is deduplicated silently).
# Each provider root is a later layer and overrides.
# meiva:link meiva/skills/README.md
def scan_tree(
    builtin_dirs: Sequence[Path], skills_root: Path, provider_roots: Sequence[Path]
) -> Tree:
    builder = SkillIndexBuilder()
    for folder in builtin_dirs:
        builder.mount_skill(folder, SkillIndex.cached([folder]).entries)
    builder.mount(skills_root, SkillIndex.cached([skills_root]).entries)
    for root in provider_roots:
        builder.new_layer()
        builder.mount(root, SkillIndex.cached([root]).entries)
    return builder.tree


# meiva:link meiva/skills/README.md
def skills_in(roots: list[Path]) -> list[Skill]:
    builder = SkillIndexBuilder()
    for root in roots:
        builder.new_layer()
        builder.mount(root, SkillIndex.cached([root]).entries)
    return flatten(builder.tree)
