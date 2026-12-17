"""Skills converge: sync repo skills into the single load dir.

`$MEIVA_HOME/skills/` is the only directory `meiva.skills` scans (plus runtime provider roots, see
`meiva/skills/__init__.py`); every top-level directory in it loads. This module lands the two
built-in source kinds there:

- repo skills:             `<repo>/meiva_builtins/skills/[<group>/]<name>/` -> `skills/<name>/`
- built-in feature skills: `<repo>/meiva_builtins/features/<f>/skills/`      -> `skills/meiva_<f>/`

`<repo>/.agents/skills/` (the kernel-contributor project skills) is NOT a source: it reaches
agents through the project-local mount instead (issue #146).

`converge_skills` is bootstrap-only: it lands a copy only when the load-dir copy is absent and
never touches an existing one, so a local edit is never clobbered. Replacing an existing copy is
the explicit `meiva skill update` (`cli/commands/extensions/skill.py`).
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from base.packages.skills.names import SkillIdentity
from cli.commands.extensions.plans.source_binding import SourceBinding, worktree_sync_refusal
from cli.commands.extensions.skill_tree import IGNORED_NAMES, contains_skill_md, preserved_subpaths


# meiva:note
# Fail when a sync would write a *worktree* checkout's sources into the prod home's load dir.
# The decision is `plans.source_binding.worktree_sync_refusal`; this resolves the two paths it
# compares. `MEIVA_CONVERGE_ALLOW_WORKTREE=1`, carried by the binding, opts out for a caller
# that means it.
def assert_repo_source_bound(repo: Path, meiva_home: Path, binding: SourceBinding) -> None:
    refusal = worktree_sync_refusal(
        binding, repo=str(repo.resolve()), home=str(meiva_home.resolve())
    )
    if refusal is not None:
        raise RuntimeError(refusal)


# meiva:note
# The binding of a sync's invoker, from the user's home directory and the process environment
# its root read: the default home is `<user home>/.meiva`.
def source_binding(user_home: Path, environ: Mapping[str, str]) -> SourceBinding:
    return SourceBinding(
        default_home=str((user_home / ".meiva").resolve()),
        allow_worktree=environ.get("MEIVA_CONVERGE_ALLOW_WORKTREE") == "1",
    )


def copy_tree(src: Path, dest: Path) -> None:
    """Replace `dest` with a copy of `src`, minus `IGNORED_NAMES`.

    The replacement is staged: the new tree is fully copied to a dot-prefixed
    temp sibling first, marker-protected subtrees under `dest` (local adapters
    living inside a managed package) are moved into the staged copy, and only
    then is `dest` swapped out (dest -> trash, staged -> dest, trash removed).
    A crash mid-copy leaves `dest` untouched — never a half-written tree that a
    later converge misreads as a user edit (#974 failure mode). A crash after
    the swap leaves at worst a dot-prefixed temp/trash dir, which the untracked
    scan and the skills panel ignore; stale ones are swept at the next copy.
    """
    if not dest.exists():
        # Fresh copy is staged too: a partial copytree landing directly on
        # `dest` would block every later converge as an untracked shadow.
        staged = dest.parent / f".{dest.name}.new"
        if staged.exists():
            shutil.rmtree(staged)
        shutil.copytree(src, staged, ignore=shutil.ignore_patterns(*IGNORED_NAMES))
        shutil.move(str(staged), str(dest))
        return
    staged = dest.parent / f".{dest.name}.new"
    trash = dest.parent / f".{dest.name}.trash"
    for leftover in (staged, trash):
        if leftover.exists():
            shutil.rmtree(leftover)
    shutil.copytree(src, staged, ignore=shutil.ignore_patterns(*IGNORED_NAMES))
    # Marker-protected subtrees under `dest` ride into the staged copy (they
    # are load-dir-local content; the source does not carry them).
    for parts in preserved_subpaths(dest):
        sub = dest.joinpath(*parts)
        if sub.exists():
            moved_to = staged.joinpath(*parts)
            moved_to.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(sub), str(moved_to))
    shutil.move(str(dest), str(trash))
    shutil.move(str(staged), str(dest))
    shutil.rmtree(trash)


@dataclass(frozen=True)
class Source:
    """One sync unit: a source dir that lands at `skills/<name>/`."""

    name: str
    key: str  # SkillIdentity.from_dir(name).key — one skill = one match_key
    src: Path


def _repo_skill_dirs(repo_skills: Path) -> list[Path]:
    """The skill directories under `meiva_builtins/skills/`, in name order.

    A directory with its own `SKILL.md` is a skill. One without only groups skills
    in the source tree (`skills/<group>/<name>/`): each child converges to
    `skills/<name>/`, so the group never reaches a skill's identity.
    """
    if not repo_skills.is_dir():
        return []
    found: list[Path] = []
    for d in sorted(repo_skills.iterdir()):
        if not d.is_dir() or d.name in IGNORED_NAMES or not contains_skill_md(d):
            continue
        if (d / "SKILL.md").is_file():
            found.append(d)
            continue
        found.extend(
            c
            for c in sorted(d.iterdir())
            if c.is_dir() and c.name not in IGNORED_NAMES and contains_skill_md(c)
        )
    return found


def iter_sources(repo: Path) -> tuple[list[Source], list[str]]:
    """Enumerate sync units in precedence order (repo skills, then built-in feature skills).
    A later source whose name is already taken is dropped and reported as a conflict."""
    sources: dict[str, Source] = {}
    conflicts: list[str] = []

    def add(name: str, src: Path) -> None:
        # One skill = one match_key: dash and underscore are one name, so a repo `foo-bar/` and
        # a feature `foo_bar/` collide; report it instead of landing both.
        key = SkillIdentity.from_dir(name).key
        prev = next((s for s in sources.values() if s.key == key), None)
        if prev is not None:
            conflicts.append(f"{src} (name '{name}' already provided by {prev.src})")
            return
        sources[name] = Source(name, key, src)

    for d in _repo_skill_dirs(repo / "meiva_builtins" / "skills"):
        add(d.name, d)
    # The repo's `.agents/skills/` project skills are deliberately NOT a source (issue #146 /
    # decision 2026-08-20): they reach agents only through the project-local mount.
    features_root = repo / "meiva_builtins" / "features"
    if features_root.is_dir():
        for p in sorted(features_root.iterdir()):
            skills_sub = p / "skills"
            if not p.name.startswith(".") and skills_sub.is_dir() and contains_skill_md(skills_sub):
                add(f"meiva_{p.name}", skills_sub)
    return list(sources.values()), conflicts


@dataclass
class SkillsConvergeResult:
    """What one converge pass did, for the caller to print / assert on."""

    copied: list[str] = field(default_factory=list[str])
    unchanged: list[str] = field(default_factory=list[str])
    # human-readable warnings: source name conflicts
    warnings: list[str] = field(default_factory=list[str])


def converge_skills(repo: Path, meiva_home: Path, binding: SourceBinding) -> SkillsConvergeResult:
    """Land every skill source missing from `<meiva_home>/skills/`. Idempotent; an existing copy
    is never touched (see the module docstring)."""
    assert_repo_source_bound(repo, meiva_home, binding)
    skills_root = meiva_home / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    result = SkillsConvergeResult()
    sources, conflicts = iter_sources(repo)
    result.warnings.extend(f"skipped {c}" for c in conflicts)
    for s in sources:
        dest = skills_root / s.name
        if dest.exists():
            result.unchanged.append(s.name)
            continue
        copy_tree(s.src, dest)
        result.copied.append(s.name)
    return result
