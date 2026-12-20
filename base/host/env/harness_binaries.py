# meiva:note
# Where an external harness CLI lives, and the PATH its child process runs with.
# The pure PATH rules live in `harness_paths.py`; these wrappers supply the default user home for
# callers that do not hold it, and add executable lookup/launch helpers.
# meiva:link meiva_meta_harness/harness/docs/harness.md

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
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
from base.paths.home import user_home

NONINTERACTIVE_BASH_SCRIPT = Path(__file__).parent / "harness" / "noninteractive_bash.sh"


def noninteractive_bash_path() -> str:
    return str(NONINTERACTIVE_BASH_SCRIPT.resolve())


def meiva_python_env(executable: str) -> dict[str, str]:
    script = Path(__file__).parent / "harness" / "meiva_python.sh"
    return {
        MEIVA_PYTHON_ENV: str(script.resolve()),
        MEIVA_PYTHON_EXECUTABLE_ENV: executable,
    }


# meiva:note
# A miss, carrying the PATH and every directory that was searched: the bare ENOENT from
# an exec names only the program, which is what made the first real spawn hard to read.
# meiva:link meiva_meta_harness/harness/docs/harness.md
class HarnessBinaryNotFoundError(FileNotFoundError):
    pass


def resolve_user_home(home: Path | None = None) -> Path:
    return user_home() if home is None else home


# meiva:note
# `HARNESS_BIN_DIRS` (or a caller's list) with the relative entries anchored at `home`.
# meiva:link meiva_meta_harness/harness/docs/harness.md
def harness_bin_dirs(
    home: Path | None = None, bin_dirs: Sequence[str] | None = None
) -> tuple[str, ...]:
    return _harness_bin_dirs(resolve_user_home(home), bin_dirs)


# meiva:note
# `(path, on_path)` for `program`; `on_path` says PATH itself resolved it. A CLI installed
# as a symlink (Homebrew's `codex` points at its npm entry) comes back as the executable
# found, not its target: the target is a script the kernel may not be able to exec.
# meiva:link meiva_meta_harness/harness/docs/harness.md
def locate_harness_binary(
    program: str,
    *,
    home: Path | None = None,
    path_env: str | None,
    bin_dirs: Sequence[str] | None = None,
) -> tuple[str | None, bool]:
    found = shutil.which(program, path=path_env) if path_env is not None else None
    if found is not None:
        return found, True
    for entry in harness_bin_dirs(home, bin_dirs):
        candidate = Path(entry) / program
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate), False
    return None, False


# meiva:note
# Absolute path of the CLI a harness session runs, or a report of what was tried. An
# explicit path (one carrying a separator) is used as given: a deployment that pins the
# binary in configuration must not be steered onto another install.
# meiva:link meiva_meta_harness/harness/docs/harness.md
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
    found, _ = locate_harness_binary(program, home=home, path_env=path_env, bin_dirs=bin_dirs)
    if found is None:
        searched = ", ".join(harness_bin_dirs(home, bin_dirs))
        raise HarnessBinaryNotFoundError(
            f"{program} was not found on PATH ({path_env or 'unset'}) or in {searched}"
        )
    return str(Path(found).absolute())


# meiva:note
# PATH for a harness child: what the host has, then every known install dir, then the
# system dirs, de-duplicated in that order.
# meiva:link meiva_meta_harness/harness/docs/harness.md
def harness_child_path(*, path_env: str | None = None, home: Path | None = None) -> str:
    return _harness_child_path(path_env=path_env, home=resolve_user_home(home))


# meiva:note
# `environ` plus a PATH the harness and its own children can resolve through. The
# allowlisted child environment deliberately carries no PATH; a session delivery point is
# where it is rebuilt, the same rule the daemon's venv activation follows.
# meiva:link meiva_meta_harness/harness/docs/harness.md
def with_harness_path(environ: Mapping[str, str], *, home: Path | None = None) -> dict[str, str]:
    return {**environ, "PATH": harness_child_path(path_env=environ.get("PATH"), home=home)}


# meiva:note
# A unit that sets its own narrow PATH sends every service under it back to the OS default,
# where `claude`/`agy` do not exist. Producers compose a unit PATH through this
# one builder and it refuses a result that omits a harness directory, so the omission
# fails where the unit is written instead of at the first spawn.
# meiva:link meiva_meta_harness/harness/docs/harness.md
def require_harness_paths(path_value: str, *, home: Path | None = None, what: str) -> str:
    return _require_harness_paths(path_value, home=resolve_user_home(home), what=what)


def harness_unit_path(*, leading: Sequence[str], home: Path | None = None, what: str) -> str:
    return _harness_unit_path(leading=leading, home=resolve_user_home(home), what=what)
