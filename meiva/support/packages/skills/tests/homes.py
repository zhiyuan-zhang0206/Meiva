"""A home a Host has started on, for a test whose skills are only the ones it writes itself."""

from pathlib import Path

from base.paths import skills_dir
from meiva.support.packages.skills import converge_skills


def start_without_builtins(home: Path) -> Path:
    """Leave `home` as a Host of a release with no built-in skills would; return its skills folder."""
    skills = skills_dir(home)
    _ = converge_skills(skills, {})
    return skills
