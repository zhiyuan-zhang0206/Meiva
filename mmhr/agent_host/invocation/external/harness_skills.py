"""Write the release's built-in skills where Agents read them: the Meiva home and the CLIs' own homes.

Every Host writes `$MEIVA_HOME/skills`, the one place the SDK loads skills from. Claude Code, Codex
and Antigravity read skills only from their own directories, and those homes belong to the account,
not to one `MEIVA_HOME`, so only the account's installed Host writes them
(`base.paths.home.is_prod_install`). Any other Host leaves all three untouched.

How a directory is shared with its user and how a copy is replaced is
`base/packages/skills/indexing/builtin_copies.py`. The Host serves without a copy that failed, and
tries again (`base/daemon/side_services.py`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.native_process.os_platform import LockTimeoutError
from base.packages.skills.indexing import (
    BuiltinSkill,
    BuiltinSkillsNotInstalledError,
    SkillsSyncReport,
    converge_skills,
    installed_builtins,
)
from base.paths import skills_dir

_log = logging.getLogger(__name__)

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


def harness_skills_root(harness: Harness, provider_home: Path) -> Path:
    return provider_home.joinpath(*_SKILLS_SUBPATH[harness])


def harness_tool_home(harness: Harness, provider_home: Path) -> Path:
    """The CLI's own directory: converge writes into a harness only when this exists."""
    if harness is Harness.ANTIGRAVITY:
        return provider_home / ".gemini"
    return provider_home


class SkillsNotCopiedError(RuntimeError):
    """Where the built-in skills are not in place, and why."""


# meiva:note
# The skills are copied once for each directory of a Host's life. A directory that has them is then
# only looked at, not copied again: that would undo, within seconds, what its user is editing.
@dataclass(slots=True)
class SkillCopies:
    """Every copy of the release's built-in skills that this Host keeps, and what is wrong with it."""

    builtins: Mapping[str, BuiltinSkill]
    meiva_home: Path
    now: Callable[[], datetime]
    # Where a harness has its provider home; None in a Host that is not the account's installed one.
    provider_home: Callable[[Harness], Path] | None
    _copied: set[Path] = field(default_factory=set[Path], init=False)
    _failed: dict[Path, str] = field(default_factory=dict[Path, str], init=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def check(self) -> None:
        """Copy what is not copied yet and find the rest still there; raises with all that is wrong."""
        unknown: list[str] = []
        home_of = self.provider_home
        with self._lock:
            self._keep(skills_dir(self.meiva_home), self._backup_for())
            for harness in EXTERNAL_HARNESSES:
                if home_of is None:
                    break
                try:
                    home = home_of(harness)
                except (OSError, RuntimeError) as exc:
                    unknown.append(f"{harness.value}: {exc}")
                else:
                    self._keep_harness(harness, home)
            wrong = [*unknown, *(f"{root}: {why}" for root, why in self._failed.items())]
        if wrong:
            raise SkillsNotCopiedError("; ".join(wrong))

    def prepare(self, harness: Harness, provider_home: Path) -> None:
        """Copy into the home an Agent is about to use, unless that was tried before. It never
        raises: `check` tells what failed, and tries again."""
        with self._lock:
            root = harness_skills_root(harness, provider_home)
            if self.provider_home is not None and root not in self._copied | self._failed.keys():
                self._keep_harness(harness, provider_home)

    def _keep_harness(self, harness: Harness, provider_home: Path) -> None:
        root = harness_skills_root(harness, provider_home)
        if harness_tool_home(harness, provider_home).is_dir():
            self._keep(root, None)
        else:
            # That CLI has no home on this machine.
            self._copied.discard(root)
            _ = self._failed.pop(root, None)

    def _keep(self, root: Path, backup_for: Callable[[str], Path] | None) -> None:
        try:
            if root in self._copied:
                _ = installed_builtins(root)
            else:
                _log_report(converge_skills(root, self.builtins, backup_for=backup_for))
        except (OSError, ValueError, LockTimeoutError, BuiltinSkillsNotInstalledError) as exc:
            self._copied.discard(root)
            self._failed[root] = str(exc)
        else:
            self._copied.add(root)
            _ = self._failed.pop(root, None)

    def _backup_for(self) -> Callable[[str], Path]:
        backups = self.meiva_home / "backups" / "skills"
        stamp = f"{self.now().astimezone(UTC):%Y%m%dT%H%M%S%fZ}"
        return lambda name: backups / f"{name}-{stamp}"


def _log_report(report: SkillsSyncReport) -> None:
    if report.written or report.removed:
        _log.info(
            "built-in skills converged into %s: wrote %s, removed %s",
            report.skills_root,
            report.written,
            report.removed,
        )
    for backup in report.backups:
        _log.warning(
            "a built-in skill in %s was edited; the edited copy is now at %s",
            report.skills_root,
            backup,
        )
    if report.preserved:
        _log.warning(
            "built-in skills missing from %s, where the user's own entries have their names: %s. "
            "To get a built-in, rename or move that entry away and restart the Host.",
            report.skills_root,
            report.preserved,
        )
