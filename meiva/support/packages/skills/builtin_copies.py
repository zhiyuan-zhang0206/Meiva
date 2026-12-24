"""Meiva's built-in skills as copies in a skills directory, and which of its entries they are.

A Host copies the built-in skills of its own release into `$MEIVA_HOME/skills` when it starts, and
the installed Host also into the skills directory of each external CLI. A skills directory is
shared with its user, so `<skills dir>/.meiva-skills.json` names each entry Meiva wrote and the
digest of that copy. An entry it does not name belongs to the user or the CLI.

A copy is replaced whole, never merged: the new copy is staged beside it and swapped in with two
renames, so a reader never opens a half-written skill. An entry being replaced is recorded as
`_WRITING` first, so after a crash the next converge still knows it as Meiva's and writes it again.
One file lock per directory keeps two converges apart.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from base.native_process.os_platform import file_lock
from meiva.support.packages.skills.index_plan import SkillFormatError, parse_skill_frontmatter

MANIFEST_NAME = ".meiva-skills.json"
_LOCK_NAME = ".meiva-skills.lock"
# A converge copies a few hundred small files; one that holds the lock longer than this is stuck.
_LOCK_TIMEOUT_S = 30.0
_MANIFEST_FORMAT: Literal[1] = 1
_WRITING = ""
_STAGED_SUFFIX = ".meiva-new"
_OLD_SUFFIX = ".meiva-old"
# What running a skill's scripts or browsing its folder leaves behind; no part of a skill.
_IGNORED = frozenset({"__pycache__", ".DS_Store", ".git"})


class BuiltinSkillsNotInstalledError(RuntimeError):
    """The skills directory has no readable record of the built-in skills a Host copied into it."""


@dataclass(frozen=True, slots=True)
class BuiltinSkill:
    name: str
    source: Path
    digest: str


@dataclass(slots=True)
class SkillsSyncReport:
    skills_root: Path
    written: list[str] = field(default_factory=list[str])
    removed: list[str] = field(default_factory=list[str])
    # Entries named like a built-in that Meiva does not own; the built-in is not in the directory.
    preserved: list[str] = field(default_factory=list[str])
    # Where the edited copies went before they were replaced or removed.
    backups: list[Path] = field(default_factory=list[Path])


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


def _skill_name(skill_dir: Path) -> str:
    fields, _body = parse_skill_frontmatter((skill_dir / "SKILL.md").read_text(encoding="utf-8"))
    return fields["name"]


def _files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED)
        found.extend(Path(dirpath, f) for f in sorted(filenames) if f not in _IGNORED)
    return found


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in _files(root):
        rel = path.relative_to(root).as_posix().encode()
        digest.update(len(rel).to_bytes(4, "big") + rel)
        data = path.read_bytes()
        digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def builtin_skills(repo: Path) -> dict[str, BuiltinSkill]:
    """Every built-in skill the tree ships (`builtin_skill_dirs`), by its frontmatter name. Two
    skills with one name are a source defect and raise."""
    skills: dict[str, BuiltinSkill] = {}
    for skill_dir in builtin_skill_dirs(repo):
        name = _skill_name(skill_dir)
        if name in skills:
            raise ValueError(f"built-in skill {name!r} at {skill_dir} and {skills[name].source}")
        skills[name] = BuiltinSkill(name, skill_dir, tree_digest(skill_dir))
    return skills


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal[1]
    skills: dict[str, str]


def _read_manifest(path: Path) -> dict[str, str]:
    """The owned entries; an unreadable or unknown manifest raises (`pydantic.ValidationError`)."""
    return dict(_Manifest.model_validate_json(path.read_bytes()).skills)


def _write_manifest(path: Path, owned: Mapping[str, str]) -> None:
    body = _Manifest(format=_MANIFEST_FORMAT, skills=dict(sorted(owned.items())))
    staged = path.with_name(f"{path.name}.new")
    with staged.open("w", encoding="utf-8") as out:
        _ = out.write(body.model_dump_json(indent=2) + "\n")
        out.flush()
        # Without it a power cut can leave an empty manifest, which no later start can repair.
        os.fsync(out.fileno())
    _ = staged.replace(path)


def installed_builtins(skills_root: Path) -> frozenset[str]:
    """The entries of `skills_root` that are Meiva's built-in skills.

    Raises:
        BuiltinSkillsNotInstalledError: no Host has started on this home yet, its copy failed, or
            the manifest is damaged.
    """
    manifest = skills_root / MANIFEST_NAME
    try:
        return frozenset(_read_manifest(manifest))
    except FileNotFoundError:
        raise BuiltinSkillsNotInstalledError(
            f"Meiva's built-in skills are not in {skills_root}: the Host copies them there when "
            "it starts. Start this home's Host once; if it has started, `meiva fleet status` "
            "says why the copy failed."
        ) from None
    except ValidationError as exc:
        raise BuiltinSkillsNotInstalledError(
            f"{manifest} is damaged, so Meiva cannot tell its built-in skills from yours. Delete "
            f"it and the built-in skill folders beside it, then restart the Host. ({exc})"
        ) from exc


def _adoptable(target: Path, name: str) -> bool:
    """A directory holding a skill of this exact name: a copy of the built-in that predates the
    manifest (earlier converges and hand-made copies)."""
    if not (target / "SKILL.md").is_file():
        return False
    try:
        return _skill_name(target) == name
    except (SkillFormatError, UnicodeDecodeError):
        return False


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


def _copy(source: Path, target: Path) -> None:
    _ = shutil.copytree(source, target, ignore=shutil.ignore_patterns(*_IGNORED))


def _take_away(target: Path) -> None:
    """Rename `target` out of the skill tree before deleting it, so no reader sees part of it."""
    _remove(target.rename(target.with_name(f".{target.name}{_OLD_SUFFIX}")))


def _replace(skill: BuiltinSkill, target: Path) -> None:
    staged = target.with_name(f".{target.name}{_STAGED_SUFFIX}")
    try:
        _copy(skill.source, staged)
    except OSError:
        # On a full disk the half copy would keep the space the next attempt needs.
        _remove(staged)
        raise
    old = target.with_name(f".{target.name}{_OLD_SUFFIX}")
    if target.is_dir():
        _ = target.rename(old)
    _ = staged.rename(target)
    _remove(old)


# meiva:note
# One converge of one skills directory, holding its lock. `backup_for` says where the edited copy
# of a skill goes, and with it which of two ownership rules applies.
#
# - Given (`$MEIVA_HOME/skills`): an entry the manifest does not name is the user's and stays. A
#   named one is compared by its content on disk, so an edit is found at the next start: the edited
#   copy goes to its backup, then the release's own copy replaces it.
# - None (an external CLI's directory): a directory that holds a skill of the built-in's name is a
#   copy from before the manifest and is taken over, and the recorded digest stands for the content.
class _Converge:
    def __init__(self, skills_root: Path, backup_for: Callable[[str], Path] | None) -> None:
        self._root = skills_root
        self._backup_for = backup_for
        self._manifest = skills_root / MANIFEST_NAME
        self._recorded = _read_manifest(self._manifest) if self._manifest.exists() else None
        self._owned = dict(self._recorded or {})
        self.report = SkillsSyncReport(skills_root)

    def run(self, builtins: Mapping[str, BuiltinSkill]) -> SkillsSyncReport:
        for suffix in (_STAGED_SUFFIX, _OLD_SUFFIX):
            for leftover in self._root.glob(f".*{suffix}"):
                _remove(leftover)
        stale = [skill for _, skill in sorted(builtins.items()) if self._needs_write(skill)]
        self._owned.update({skill.name: _WRITING for skill in stale})
        self._save()
        for skill in stale:
            _replace(skill, self._root / skill.name)
            self._owned[skill.name] = skill.digest
            self.report.written.append(skill.name)
        for name in sorted(set(self._owned) - set(builtins)):
            self._retire(name)
        self._save()
        return self.report

    def _save(self) -> None:
        if self._owned != self._recorded:
            _write_manifest(self._manifest, self._owned)
            self._recorded = dict(self._owned)

    def _needs_write(self, skill: BuiltinSkill) -> bool:
        target = self._root / skill.name
        if not os.path.lexists(target):
            return True
        if not self._is_ours(target):
            _ = self._owned.pop(skill.name, None)
            self.report.preserved.append(skill.name)
            return False
        content = self._content(target)
        if content == skill.digest:
            self._owned[skill.name] = skill.digest
            return False
        self._keep_edits(target, content)
        return True

    def _is_ours(self, target: Path) -> bool:
        if target.is_symlink() or not target.is_dir():
            return False
        if target.name in self._owned:
            return True
        return self._backup_for is None and _adoptable(target, target.name)

    def _content(self, target: Path) -> str | None:
        if self._backup_for is None:
            return self._owned.get(target.name)
        return tree_digest(target)

    def _keep_edits(self, target: Path, content: str | None) -> None:
        if self._backup_for is None or self._owned[target.name] in (_WRITING, content):
            return
        backup = self._backup_for(target.name)
        _copy(target, backup)
        self.report.backups.append(backup)

    def _retire(self, name: str) -> None:
        target = self._root / name
        if os.path.lexists(target) and self._is_ours(target):
            self._keep_edits(target, self._content(target))
            _take_away(target)
        del self._owned[name]
        self.report.removed.append(name)


def converge_skills(
    skills_root: Path,
    builtins: Mapping[str, BuiltinSkill],
    *,
    backup_for: Callable[[str], Path] | None = None,
) -> SkillsSyncReport:
    """Make the Meiva-owned entries of `skills_root` exactly `builtins`; touch nothing else."""
    skills_root.mkdir(mode=0o755, parents=True, exist_ok=True)
    with file_lock(skills_root / _LOCK_NAME, timeout_s=_LOCK_TIMEOUT_S):
        return _Converge(skills_root, backup_for).run(builtins)
