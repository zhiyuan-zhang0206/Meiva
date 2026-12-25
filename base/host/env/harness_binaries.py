# meiva:note
# Where an external harness CLI lives, and the PATH its child process runs with.
# The pure PATH rules live in `harness_paths.py`; callers pass the resolved account home,
# and these helpers add executable lookup/launch behavior.
# meiva:link base/lm/harness/docs/harness.md

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from pathlib import Path

from base.host.env.agent_env import (
    MACOS_GNU_BIN_DIRS as MACOS_GNU_BIN_DIRS,
)
from base.host.env.agent_env import (
    MEIVA_PYTHON_ENV,
    MEIVA_PYTHON_EXECUTABLE_ENV,
)
from base.host.env.harness_paths import (
    HARNESS_BIN_DIRS as HARNESS_BIN_DIRS,
)
from base.host.env.harness_paths import (
    HarnessPathIncompleteError as HarnessPathIncompleteError,
)
from base.host.env.harness_paths import harness_bin_dirs as _harness_bin_dirs
from base.host.env.harness_paths import harness_child_path as _harness_child_path
from base.host.env.harness_paths import harness_unit_path as _harness_unit_path
from base.host.env.harness_paths import require_harness_paths as _require_harness_paths


def meiva_python_env(executable: str) -> dict[str, str]:
    script = Path(__file__).parent / "harness" / "meiva_python.sh"
    return {
        MEIVA_PYTHON_ENV: str(script.resolve()),
        MEIVA_PYTHON_EXECUTABLE_ENV: executable,
    }


# meiva:note
# A miss, carrying the PATH and every directory that was searched: the bare ENOENT from
# an exec names only the program, which is what made the first real spawn hard to read.
# meiva:link base/lm/harness/docs/harness.md
class HarnessBinaryNotFoundError(FileNotFoundError):
    pass


def _resolved_bin_dirs(home: Path | None, bin_dirs: Sequence[str] | None) -> tuple[str, ...]:
    if home is not None:
        return _harness_bin_dirs(home, bin_dirs)
    entries = HARNESS_BIN_DIRS if bin_dirs is None else bin_dirs
    if any(not Path(entry).is_absolute() for entry in entries):
        raise ValueError("home is required when bin_dirs contains relative directories")
    return tuple(entries)


# meiva:note
# `HARNESS_BIN_DIRS` (or a caller's list) with the relative entries anchored at `home`.
# meiva:link base/lm/harness/docs/harness.md
def harness_bin_dirs(home: Path, bin_dirs: Sequence[str] | None = None) -> tuple[str, ...]:
    return _harness_bin_dirs(home, bin_dirs)


def _locate_in_dirs(
    program: str, *, path_env: str | None, dirs: Sequence[str]
) -> tuple[str | None, bool]:
    found = shutil.which(program, path=path_env) if path_env is not None else None
    if found is not None:
        return found, True
    for entry in dirs:
        candidate = Path(entry) / program
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate), False
    return None, False


# meiva:note
# `(path, on_path)` for `program`; `on_path` says PATH itself resolved it. A CLI installed
# as a symlink (Homebrew's `codex` points at its npm entry) comes back as the executable
# found, not its target: the target is a script the kernel may not be able to exec.
# meiva:link base/lm/harness/docs/harness.md
def locate_harness_binary(
    program: str,
    *,
    home: Path,
    path_env: str | None,
    bin_dirs: Sequence[str] | None = None,
) -> tuple[str | None, bool]:
    return _locate_in_dirs(program, path_env=path_env, dirs=harness_bin_dirs(home, bin_dirs))


# meiva:note
# Absolute path of the CLI a harness session runs, or a report of what was tried. An
# explicit path (one carrying a separator) is used as given: a deployment that pins the
# binary in configuration must not be steered onto another install.
# meiva:link base/lm/harness/docs/harness.md
def resolve_harness_binary(
    program: str,
    *,
    home: Path | None = None,
    path_env: str | None,
    bin_dirs: Sequence[str] | None = None,
) -> str:
    if os.sep in program:
        if Path(program).is_file() and os.access(program, os.X_OK):
            return program
        raise HarnessBinaryNotFoundError(f"{program} is not an executable file")
    dirs = _resolved_bin_dirs(home, bin_dirs)
    found, _ = _locate_in_dirs(program, path_env=path_env, dirs=dirs)
    if found is None:
        searched = ", ".join(dirs)
        raise HarnessBinaryNotFoundError(
            f"{program} was not found on PATH ({path_env or 'unset'}) or in {searched}"
        )
    return str(Path(found).absolute())


# meiva:note
# PATH for a harness child: what the host has, then every known install dir, then the
# system dirs, de-duplicated in that order.
# meiva:link base/lm/harness/docs/harness.md
def harness_child_path(*, path_env: str | None = None, home: Path) -> str:
    return _harness_child_path(path_env=path_env, home=home)


# meiva:note
# A unit that sets its own narrow PATH sends every service under it back to the OS default,
# where `claude`/`agy` do not exist. Producers compose a unit PATH through this
# one builder and it refuses a result that omits a harness directory, so the omission
# fails where the unit is written instead of at the first spawn.
# meiva:link base/lm/harness/docs/harness.md
def require_harness_paths(path_value: str, *, home: Path, what: str) -> str:
    return _require_harness_paths(path_value, home=home, what=what)


def harness_unit_path(*, leading: Sequence[str], home: Path, what: str) -> str:
    return _harness_unit_path(leading=leading, home=home, what=what)
