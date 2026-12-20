# meiva:note
# The built-in skills every live catalog carries (read from the code tree), for a test that asserts
# only on the skills it installed itself.

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from base.packages.skills.tree import Skill, flatten, identifier
from base.paths import repo_root
from meiva.support.packages.skills import builtin_skill_dirs, scan_tree

# A user skills folder that does not exist: the scan mounts the built-ins alone.
_NO_USER_SKILLS = Path("/nonexistent/meiva-user-skills")


def builtin_identifiers() -> frozenset[str]:
    tree = scan_tree(builtin_skill_dirs(repo_root()), _NO_USER_SKILLS, ())
    return frozenset(identifier(s) for s in flatten(tree))


def builtin_top_level() -> list[str]:
    """The top-level `meiva.skills` names the built-ins give, sorted."""
    return sorted(scan_tree(builtin_skill_dirs(repo_root()), _NO_USER_SKILLS, ()))


def installed_names(skills: Iterable[Skill]) -> list[str]:
    """The names of `skills` minus the built-ins, in order."""
    builtins = builtin_identifiers()
    return [s["name"] for s in skills if identifier(s) not in builtins]
