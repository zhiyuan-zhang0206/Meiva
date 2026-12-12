import os
import sys
from pathlib import Path

from base.log import logger
from base.native_process.root_control.instance_lock import (
    AlreadyRunningError,
    acquire_instance_lock,
    release_instance_lock,
)
from base.paths import run_dir

_INSTANCE_LOCK = "agent_host.lock"

__all__ = ["HeldInstanceLock", "host_serving", "take_instance_lock"]


class HeldInstanceLock:
    def __init__(self, configured_home: Path) -> None:
        self._home = configured_home.resolve()
        runtime = run_dir(self._home)
        if runtime.resolve() != runtime:
            raise ValueError("agent-host run directory must belong to the canonical home")
        self._fd: int | None = acquire_instance_lock(runtime, _INSTANCE_LOCK)
        self._owner_mounted = False

    @property
    def home(self) -> Path:
        return self._home

    def claim_owner_home(self) -> Path:
        if self._fd is None:
            raise RuntimeError("owner-local mount requires a held instance lock")
        if self._owner_mounted:
            raise RuntimeError("owner-local writer already mounted")
        lock_path = run_dir(self._home) / _INSTANCE_LOCK
        held = os.fstat(self._fd)
        current = lock_path.stat(follow_symlinks=False)
        if not os.path.samestat(held, current):
            raise RuntimeError("agent-host instance lock no longer matches the canonical home")
        self._owner_mounted = True
        return self._home

    def close(self) -> None:
        fd = self._fd
        if fd is not None:
            self._fd = None
            release_instance_lock(fd)


# meiva:note
# One agent host serves a home. The lock on `<home>/run/agent_host.lock` lasts as long as
# the host and its fd is never inherited by an exec child. A second host exits at once.
def take_instance_lock(home: Path) -> HeldInstanceLock:
    try:
        return HeldInstanceLock(home)
    except AlreadyRunningError as exc:
        logger.error(
            "[agent-host] {error}; another agent host is serving this home, exiting",
            error=str(exc),
        )
        sys.exit(1)


# meiva:note
# Whether an agent host serves `home` right now: its instance lock is held. A free lock is
# taken and released at once, so asking never delays the host that starts next.
def host_serving(home: Path) -> bool:
    try:
        fd = acquire_instance_lock(run_dir(home), _INSTANCE_LOCK)
    except AlreadyRunningError:
        return True
    release_instance_lock(fd)
    return False
