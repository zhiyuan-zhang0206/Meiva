"""Converge Meiva's built-in skills into an external harness's own skills directory.

The host runs Claude Code, Codex and Antigravity with their user-level homes, and those CLIs
read skills only from their own directories. The host is the one writer of the entries it owns
there: `<skills dir>/.meiva-skills.json` names each Meiva-owned entry and the digest of the copy
Meiva wrote. Every other entry belongs to the user or the CLI and is never written or removed.

Those homes belong to the account, not to one `MEIVA_HOME`, so only the account's installed Host
writes them (`base.paths.home.is_prod_install`). Any other Host leaves all three untouched.

Each replacement is one staged copy plus two renames, so a crash leaves either the old or the new
copy (and at worst a dot-prefixed staging directory, which the next converge removes). A failure
is reported by the caller and the host keeps serving; the manual fix is to delete the named
entry (and its manifest line, or the whole manifest) and restart the host.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from base.api_contracts.agent_contract import Harness
from base.paths.home import is_prod_install
from meiva.support.packages.skills import (
    SkillFormatError,
    builtin_skill_dirs,
    parse_skill_frontmatter,
)

_log = logging.getLogger(__name__)

MANIFEST_NAME = ".meiva-skills.json"
_MANIFEST_FORMAT: Literal[1] = 1
_IGNORED = frozenset({"__pycache__", ".DS_Store", ".git"})
# meiva:note
# The directory each harness's CLI scans for user-level `<skill>/SKILL.md`, under the provider
# home `HostConfig.default_external_provider_home` resolves. Antigravity's provider home is the
# user's home, and `agy` reads `~/.gemini/config/skills/` (its own help text names it).
_SKILLS_SUBPATH: Mapping[Harness, tuple[str, ...]] = {
    Harness.CLAUDE_CODE: ("skills",),
    Harness.CODEX: ("skills",),
    Harness.ANTIGRAVITY: (".gemini", "config", "skills"),
}
EXTERNAL_HARNESSES: tuple[Harness, ...] = tuple(_SKILLS_SUBPATH)


@dataclass(frozen=True, slots=True)
class BuiltinSkill:
    name: str
    source: Path
    digest: str


@dataclass(frozen=True, slots=True)
class SkillsSyncReport:
    skills_root: Path
    written: tuple[str, ...]
    removed: tuple[str, ...]
    # Entries named like a built-in that Meiva does not own (a symlink or a user-authored skill).
    preserved: tuple[str, ...]


def harness_skills_root(harness: Harness, provider_home: Path) -> Path:
    return provider_home.joinpath(*_SKILLS_SUBPATH[harness])


def harness_tool_home(harness: Harness, provider_home: Path) -> Path:
    """The CLI's own directory: converge writes into a harness only when this exists."""
    if harness is Harness.ANTIGRAVITY:
        return provider_home / ".gemini"
    return provider_home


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
    if not path.exists():
        return {}
    return dict(_Manifest.model_validate_json(path.read_bytes()).skills)


def _write_manifest(path: Path, owned: Mapping[str, str]) -> None:
    body = _Manifest(format=_MANIFEST_FORMAT, skills=dict(sorted(owned.items())))
    staged = path.with_name(f"{path.name}.new")
    _ = staged.write_text(body.model_dump_json(indent=2) + "\n", encoding="utf-8")
    _ = staged.replace(path)


def _adoptable(target: Path, name: str) -> bool:
    """An unowned real directory holding a skill of this exact name: a copy of the built-in that
    predates the manifest (earlier converges and hand-made copies), which Meiva takes over."""
    if target.is_symlink() or not target.is_dir() or not (target / "SKILL.md").is_file():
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


def _replace(skill: BuiltinSkill, target: Path) -> None:
    staged = target.with_name(f".{target.name}.meiva-new")
    old = target.with_name(f".{target.name}.meiva-old")
    _remove(staged)
    _remove(old)
    _ = shutil.copytree(skill.source, staged, ignore=shutil.ignore_patterns(*_IGNORED))
    if os.path.lexists(target):
        _ = target.rename(old)
    _ = staged.rename(target)
    _remove(old)


def converge_harness_skills(
    skills_root: Path, builtins: Mapping[str, BuiltinSkill]
) -> SkillsSyncReport:
    """Make the Meiva-owned entries of `skills_root` exactly `builtins`; touch nothing else."""
    skills_root.mkdir(mode=0o755, parents=True, exist_ok=True)
    manifest_path = skills_root / MANIFEST_NAME
    owned = _read_manifest(manifest_path)
    before = dict(owned)
    written: list[str] = []
    preserved: list[str] = []
    for name, skill in sorted(builtins.items()):
        target = skills_root / name
        if name in owned:
            if owned[name] == skill.digest and target.is_dir() and not target.is_symlink():
                continue
            if target.is_symlink():
                # The user replaced Meiva's copy with their own link: it is theirs now.
                del owned[name]
                preserved.append(name)
                continue
        elif os.path.lexists(target) and not _adoptable(target, name):
            preserved.append(name)
            continue
        _replace(skill, target)
        owned[name] = skill.digest
        written.append(name)
    removed: list[str] = []
    for name in sorted(set(owned) - set(builtins)):
        target = skills_root / name
        if not target.is_symlink():
            _remove(target)
        del owned[name]
        removed.append(name)
    if owned != before or not manifest_path.exists():
        _write_manifest(manifest_path, owned)
    return SkillsSyncReport(skills_root, tuple(written), tuple(removed), tuple(preserved))


def sync_harness_home(
    harness: Harness, provider_home: Path, builtins: Mapping[str, BuiltinSkill]
) -> SkillsSyncReport | None:
    """Converge one harness home, or None when that CLI has no home on this machine."""
    if not harness_tool_home(harness, provider_home).is_dir():
        return None
    return converge_harness_skills(harness_skills_root(harness, provider_home), builtins)


@dataclass(frozen=True, slots=True)
class HarnessSkills:
    """The built-in skills the installed Host ships, converged into each external harness home."""

    builtins: Mapping[str, BuiltinSkill]

    @classmethod
    def of_install(cls, repo: Path, *, meiva_home: Path, user_home: Path) -> HarnessSkills | None:
        """The skills at `repo`, or None when this is not the account's installed Host."""
        if not is_prod_install(repo=repo, home=meiva_home, user_home=user_home):
            return None
        return cls(builtin_skills(repo))

    def prepare(self, harness: Harness, provider_home: Path) -> None:
        """Converge one harness home; a failure is logged and the harness still starts."""
        try:
            report = sync_harness_home(harness, provider_home, self.builtins)
        except (OSError, ValueError) as exc:
            _log.error("built-in skills not converged into %s: %s", provider_home, exc)
            return
        if report is None:
            return
        if report.written or report.removed:
            _log.info(
                "built-in skills converged into %s: wrote %s, removed %s",
                report.skills_root,
                list(report.written),
                list(report.removed),
            )
        if report.preserved:
            _log.warning(
                "built-in skills not written over entries Meiva does not own in %s: %s",
                report.skills_root,
                list(report.preserved),
            )

    def prepare_all(self, provider_home: Callable[[Harness], Path]) -> None:
        for harness in EXTERNAL_HARNESSES:
            try:
                home = provider_home(harness)
            except (OSError, RuntimeError) as exc:
                _log.error("built-in skills not converged for %s: %s", harness.value, exc)
                continue
            self.prepare(harness, home)
