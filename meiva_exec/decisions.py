# meiva:note
# The Execution Host's decisions as pure functions of their inputs; `unit.py` and `supervisor.py`
# read the world and carry them out.
# meiva:link meiva_exec/README.md

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .protocol import KilledBy, UnitKind

# meiva:note
# The poll cadence: cancel and deadline answer within one beat plus signal delivery.
POLL_INTERVAL_S = 0.05

# meiva:note
# What a stopped unit gets before its group is killed: a cancel (SIGINT) or a deadline (SIGTERM)
# gets `base.native_process.exec_domain.KILL_GRACE_S`; the Execution Host's own shutdown, when
# the host closes E7, gets this longer SIGTERM grace.
SHUTDOWN_GRACE_S = 5.0

# meiva:note
# A descendant that left the process group may keep the output pipe open past the group kill;
# the tail it still writes is dropped after this long.
OUTPUT_DRAIN_TIMEOUT_S = 5.0

# meiva:note
# How many Execution Host deaths the host accepts inside the window before it stops respawning
# and reports itself unhealthy.
CRASH_LIMIT = 5
CRASH_WINDOW_S = 60.0

_UNIT_MODULES: dict[UnitKind, str] = {UnitKind.EXEC_RUN: "agent.execution.child"}


class Stop(Enum):
    CANCEL = "cancel"
    DEADLINE = "deadline"
    SHUTDOWN = "shutdown"


# meiva:note
# One poll beat's decision. A cancel outranks the deadline on the same beat; the host's
# shutdown outranks both, because nothing is left to report to.
def poll_stop(
    *, now: float, deadline: float, cancel_requested: bool, shutdown_requested: bool = False
) -> Stop | None:
    if shutdown_requested:
        return Stop.SHUTDOWN
    if cancel_requested:
        return Stop.CANCEL
    return Stop.DEADLINE if now > deadline else None


def killed_by(stop: Stop | None) -> KilledBy:
    match stop:
        case None:
            return KilledBy.NONE
        case Stop.DEADLINE:
            return KilledBy.TIMEOUT
        case Stop.CANCEL | Stop.SHUTDOWN:
            return KilledBy.CANCEL


# meiva:note
# A unit's command line: the Execution Host's own interpreter, isolated (`-I` keeps the working
# directory and the Python environment out of import resolution), without bytecode writes, in
# UTF-8 mode, running the module its kind names.
def unit_argv(kind: UnitKind, executable: str) -> tuple[str, ...]:
    return (executable, "-I", "-B", "-X", "utf8", "-m", _UNIT_MODULES[kind])


def _inside_checkout(cwd: Path, checkout_root: Path) -> bool:
    return (
        cwd.is_relative_to(checkout_root)
        and not cwd.is_relative_to(checkout_root / ".worktrees")
        and not cwd.is_relative_to(checkout_root / ".claude" / "worktrees")
    )


# meiva:note
# A unit's environment: the submitter's, except that a unit working outside the checkout this
# interpreter is installed from (a nested worktree counts as outside) drops `VIRTUAL_ENV`, so a
# bare `uv` there cannot target this checkout's editable venv.
def unit_environment(
    env: Mapping[str, str], *, cwd: Path, source_root: Path | None
) -> dict[str, str]:
    result = dict(env)
    if source_root is not None and not _inside_checkout(cwd, source_root):
        _ = result.pop("VIRTUAL_ENV", None)
    return result


# meiva:note
# The recent deaths of the Execution Host that still count, and whether the host must stop
# respawning it: `CRASH_LIMIT` deaths within `CRASH_WINDOW_S`.
@dataclass(frozen=True)
class CrashWindow:
    deaths: tuple[float, ...] = ()

    def record(self, now: float) -> CrashWindow:
        return CrashWindow((*(t for t in self.deaths if now - t < CRASH_WINDOW_S), now))

    @property
    def exhausted(self) -> bool:
        return len(self.deaths) >= CRASH_LIMIT
