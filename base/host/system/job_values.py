from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

__all__ = [
    "LAUNCHD_LABEL_PREFIX",
    "JobRoots",
    "cron_environment",
    "launchd_environment",
    "plist_path",
]

LAUNCHD_LABEL_PREFIX = "com.meiva"


# meiva:note
# Converge supplies these already captured command values before any job-specific I/O.
#
# The three fields are all paths, so a swapped argument is invisible to the type checker: they
# are keyword-only, and each must be absolute (a relative path would follow the working
# directory of whoever registers the job).
@dataclass(frozen=True, kw_only=True)
class JobRoots:
    home: Path
    repo: Path
    user_home: Path

    def __post_init__(self) -> None:
        for name, path in (("home", self.home), ("repo", self.repo), ("user_home", self.user_home)):
            if not path.is_absolute():
                raise ValueError(f"JobRoots.{name} must be an absolute path, got {path!r}")


def plist_path(label: str, *, user_home: Path) -> Path:
    return user_home / "Library" / "LaunchAgents" / f"{label}.plist"


# meiva:note
# The variable assignments a crontab line carries ahead of its command; `extra` is the job's own
# declarations, quoted the same way as the home.
def cron_environment(home: Path, extra: tuple[tuple[str, str], ...] = ()) -> str:
    entries = (("MEIVA_HOME", str(home)), *extra)
    return " ".join(f"{key}={shlex.quote(value)}" for key, value in entries) + " "


def launchd_environment(
    *, home: Path, path_env: str, indent: str, extra: tuple[tuple[str, str], ...]
) -> str:
    entries = {"MEIVA_HOME": str(home), "PATH": path_env, **dict(extra)}
    return (
        f"{indent}<key>EnvironmentVariables</key>\n"
        f"{indent}<dict>\n"
        + "".join(
            f"{indent}    <key>{escape(key)}</key>\n{indent}    <string>{escape(value)}</string>\n"
            for key, value in entries.items()
        )
        + f"{indent}</dict>"
    )
