# meiva:note
# The two file-creation masks of a Meiva host. A launchd unit runs under `UNIT_UMASK`, so the
# databases, logs and sockets its process creates are owner-only. Work done on behalf of an agent or a
# terminal user runs under `AGENT_CHILD_UMASK`, the mask a login shell has, so a file such work
# creates keeps the mode it had before the units were narrowed.
#
# A unit's plist carries `UNIT_UMASK` as launchd's `Umask` key; the key is an integer, so
# `0o077` is written as 63. Every spawn site that starts agent or terminal work resets the mask
# for the child only, through this module: `subprocess` and the asyncio launchers take
# `umask=AGENT_CHILD_UMASK`, a forked child calls `reset_agent_umask()` before it execs, and a
# program the SDK launches for us goes through `launcher_for` because the SDK has no such
# argument. Nothing changes the mask of the spawning process, which keeps `UNIT_UMASK`.
# meiva:link base/native_process/README.md

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final

UNIT_UMASK: Final[int] = 0o077
AGENT_CHILD_UMASK: Final[int] = 0o022

# The script `launcher_for` points a caller at: it applies `AGENT_CHILD_UMASK`, then execs the
# program its target variable names with the arguments it was given.
AGENT_UMASK_LAUNCHER: Final[Path] = Path(__file__).with_name("agent_umask_exec.sh")
AGENT_UMASK_TARGET_ENV: Final[str] = "MEIVA_AGENT_UMASK_TARGET"


# meiva:note
# For the child of a fork, between the fork and the exec. `os.umask` is one system call and takes
# no Python-level lock, so it is safe in a child forked from a multi-threaded parent.
def reset_agent_umask() -> None:
    _ = os.umask(AGENT_CHILD_UMASK)


# meiva:note
# For a program an SDK starts itself and whose launch call takes no `umask`: the SDK is given the
# launcher script as the program and the real program in the environment it passes down. The
# launcher removes the variable before it execs, so the target's own children never see it.
def launcher_for(target: str, environ: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    return str(AGENT_UMASK_LAUNCHER), {**environ, AGENT_UMASK_TARGET_ENV: target}
