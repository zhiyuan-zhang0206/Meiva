# meiva:note
# The pure harness PATH rules: install directories, child PATH composition and unit PATH
# validation. Callers pass the resolved account home; the effectful wrapper that falls back to
# `user_home()` lives in `harness_binaries.py`.
# meiva:link meiva_meta_harness/harness/docs/harness.md

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from base.host.env.agent_env import MACOS_GNU_BIN_DIRS

__all__ = [
    "HARNESS_BIN_DIRS",
    "MACOS_GNU_BIN_DIRS",
    "HarnessPathIncompleteError",
    "harness_bin_dirs",
    "harness_child_path",
    "harness_unit_path",
    "require_harness_paths",
]

# meiva:note
# The directories a harness CLI is installed into outside PATH: user-local installs and
# the two system prefixes.
# meiva:link meiva_meta_harness/harness/docs/harness.md
HARNESS_BIN_DIRS = (
    ".local/bin",
    ".npm-global/bin",
    ".bun/bin",
    ".claude/local",
    "/usr/local/bin",
    "/opt/homebrew/bin",
)
_SYSTEM_BIN_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")


class HarnessPathIncompleteError(RuntimeError):
    pass


def harness_bin_dirs(home: Path, bin_dirs: Sequence[str] | None = None) -> tuple[str, ...]:
    entries = HARNESS_BIN_DIRS if bin_dirs is None else bin_dirs
    return tuple(entry if Path(entry).is_absolute() else str(home / entry) for entry in entries)


def _child_bin_dirs(home: Path) -> list[str]:
    dirs: list[str] = []
    for entry in harness_bin_dirs(home):
        if entry == "/opt/homebrew/bin":
            dirs.extend(MACOS_GNU_BIN_DIRS)
        dirs.append(entry)
    return dirs


def harness_child_path(*, path_env: str | None, home: Path) -> str:
    entries = [
        *(path_env or "").split(os.pathsep),
        *_child_bin_dirs(home),
        *_SYSTEM_BIN_DIRS,
    ]
    return os.pathsep.join(dict.fromkeys(entry for entry in entries if entry))


def require_harness_paths(path_value: str, *, home: Path, what: str) -> str:
    entries = set(path_value.split(os.pathsep))
    missing = [entry for entry in harness_bin_dirs(home) if entry not in entries]
    if missing:
        raise HarnessPathIncompleteError(
            f"{what} omits harness install directories: {', '.join(missing)}"
        )
    return path_value


def harness_unit_path(*, leading: Sequence[str], home: Path, what: str) -> str:
    entries = [*leading, *_child_bin_dirs(home), *_SYSTEM_BIN_DIRS]
    joined = os.pathsep.join(dict.fromkeys(entry for entry in entries if entry))
    return require_harness_paths(joined, home=home, what=what)
