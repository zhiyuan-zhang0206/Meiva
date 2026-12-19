import json
import os
import sys
from pathlib import Path

import psutil

from base.log import logger
from base.native_process.ownership import OwnedProcess
from base.paths import agent_host_lock_path, run_dir

__all__ = ["AlreadyRunningError", "HeldInstanceLock", "take_instance_lock"]


# meiva:note
# Another live process already holds this host's instance lock.
class AlreadyRunningError(RuntimeError): ...


def _acquire_instance_lock(run_dir: Path, name: str) -> int:
    run_dir.mkdir(parents=True, exist_ok=True)
    lock_path = run_dir / name
    import fcntl

    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise AlreadyRunningError(
            f"another process already holds the instance lock {lock_path}"
        ) from exc
    identity = OwnedProcess.capture(psutil.Process())
    payload = (json.dumps(identity.record()) + "\n").encode()
    os.ftruncate(fd, 0)
    os.write(fd, payload)
    logger.info("instance lock acquired at {}", lock_path)
    return fd


def _release_instance_lock(fd: int) -> None:
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError as exc:
        logger.debug("instance lock release failed: {}", exc)
    os.close(fd)


class HeldInstanceLock:
    def __init__(self, configured_home: Path) -> None:
        self._home = configured_home.resolve()
        runtime = run_dir(self._home)
        if runtime.resolve() != runtime:
            raise ValueError("agent-host run directory must belong to the canonical home")
        self._fd: int | None = _acquire_instance_lock(
            runtime, agent_host_lock_path(self._home).name
        )
        self._host_mounted = False

    @property
    def home(self) -> Path:
        return self._home

    def claim_host_home(self) -> Path:
        if self._fd is None:
            raise RuntimeError("host-local mount requires a held instance lock")
        if self._host_mounted:
            raise RuntimeError("host-local writer already mounted")
        lock_path = agent_host_lock_path(self._home)
        held = os.fstat(self._fd)
        current = lock_path.stat(follow_symlinks=False)
        if not os.path.samestat(held, current):
            raise RuntimeError("agent-host instance lock no longer matches the canonical home")
        self._host_mounted = True
        return self._home

    def close(self) -> None:
        fd = self._fd
        if fd is not None:
            self._fd = None
            _release_instance_lock(fd)


# meiva:note
# One agent host serves a home. The lock on `<home>/run/agent_host.lock` lasts as long as
# the host and its fd is never inherited by an exec child; the file records the
# holding process's native birth for the host-owned browser identity check. A
# second host exits at once.
def take_instance_lock(home: Path) -> HeldInstanceLock:
    try:
        return HeldInstanceLock(home)
    except AlreadyRunningError as exc:
        logger.error(
            "[agent-host] {error}; another agent host is serving this home, exiting",
            error=str(exc),
        )
        sys.exit(1)
