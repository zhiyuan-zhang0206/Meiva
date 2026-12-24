"""Write the release's built-in skills where Agents read them: the Meiva home and the CLIs' own homes.

Every Host writes `$MEIVA_HOME/skills`, the one place the SDK loads skills from. Claude Code, Codex
and Antigravity read skills only from their own directories, and those homes belong to the account,
not to one `MEIVA_HOME`, so only the account's installed Host writes them
(`base.paths.home.is_prod_install`). Any other Host leaves all three untouched.

How a directory is shared with its user and how a copy is replaced is
`meiva/support/packages/skills/builtin_copies.py`. A failure is logged and the Host keeps serving.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from base.api_contracts.agent_contract import Harness
from base.native_process.os_platform import LockTimeoutError
from base.paths import skills_dir
from base.paths.home import is_prod_install
from meiva.support.packages.skills import (
    BuiltinSkill,
    converge_skills,
)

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


def _converge_and_log(
    skills_root: Path,
    builtins: Mapping[str, BuiltinSkill],
    *,
    backup_for: Callable[[str], Path] | None = None,
) -> None:
    try:
        report = converge_skills(skills_root, builtins, backup_for=backup_for)
    except (OSError, ValueError, LockTimeoutError) as exc:
        _log.error("built-in skills not converged into %s: %s", skills_root, exc)
        return
    if report.written or report.removed:
        _log.info(
            "built-in skills converged into %s: wrote %s, removed %s",
            skills_root,
            report.written,
            report.removed,
        )
    for backup in report.backups:
        _log.warning(
            "a built-in skill in %s was edited; the edited copy is now at %s", skills_root, backup
        )
    if report.preserved:
        _log.warning(
            "built-in skills missing from %s, where the user's own entries have their names: %s. "
            "To get a built-in, rename or move that entry away and restart the Host.",
            skills_root,
            report.preserved,
        )


def write_home_skills(
    builtins: Mapping[str, BuiltinSkill], *, meiva_home: Path, now: datetime
) -> None:
    """Make `$MEIVA_HOME/skills` hold this release's built-in skills beside the user's own."""
    backups = meiva_home / "backups" / "skills"
    stamp = f"{now.astimezone(UTC):%Y%m%dT%H%M%S%fZ}"
    _converge_and_log(
        skills_dir(meiva_home),
        builtins,
        backup_for=lambda name: backups / f"{name}-{stamp}",
    )


@dataclass(frozen=True, slots=True)
class HarnessSkills:
    """The built-in skills the installed Host ships, converged into each external harness home."""

    builtins: Mapping[str, BuiltinSkill]

    @classmethod
    def of_install(
        cls, builtins: Mapping[str, BuiltinSkill], repo: Path, *, meiva_home: Path, user_home: Path
    ) -> HarnessSkills | None:
        """The skills to write, or None when `repo` is not the account's installed Host."""
        if not is_prod_install(repo=repo, home=meiva_home, user_home=user_home):
            return None
        return cls(builtins)

    def prepare(self, harness: Harness, provider_home: Path) -> None:
        """Converge one harness home, or do nothing when that CLI has no home on this machine."""
        if not harness_tool_home(harness, provider_home).is_dir():
            return
        _converge_and_log(harness_skills_root(harness, provider_home), self.builtins)

    def prepare_all(self, provider_home: Callable[[Harness], Path]) -> None:
        for harness in EXTERNAL_HARNESSES:
            try:
                home = provider_home(harness)
            except (OSError, RuntimeError) as exc:
                _log.error("built-in skills not converged for %s: %s", harness.value, exc)
                continue
            self.prepare(harness, home)
