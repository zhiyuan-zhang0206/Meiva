from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO

from scripts.provision.apt_lock import (
    EXIT_FREE,
    EXIT_HELD,
    lock_is_free,
    main,
    wait_for_lock,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ACTIONS = (_REPO_ROOT / ".github/actions/install-playwright-deps/action.yml",)

# meiva:note
# The holder is a real second process taking the same fcntl write lock apt takes, started
# from the repository rather than from a `-c` string so the restricted-Python rule can see
# it. A test that only created the lock file would pass against the bug.
# meiva:link scripts/provision/apt_lock.py
_HOLDER = Path(__file__).with_name("lock_holder.py")


class Holder:
    def __init__(self, lock: Path) -> None:
        # meiva:note
        # The child runs this repository's holder script, never a command string; the only
        # variable part is the lock path the test owns, so the directive below is about a
        # fixed interpreter and fixed script rather than untrusted input.
        # meiva:link scripts/provision/tests/lock_holder.py
        self._process = subprocess.Popen(  # noqa: S603
            [sys.executable, str(_HOLDER), str(lock)],
            stdout=subprocess.PIPE,
            text=True,
        )
        stdout: IO[str] | None = self._process.stdout
        assert stdout is not None
        assert stdout.readline().strip() == "locked"

    def release(self) -> None:
        self._process.terminate()
        self._process.wait(timeout=10)


def test_a_free_lock_is_reported_without_waiting(tmp_path: Path) -> None:
    lock = tmp_path / "lock-frontend"
    lock.write_text("", encoding="utf-8")

    assert lock_is_free(lock) is True
    assert main(["--lock", str(lock), "--timeout", "0"]) == EXIT_FREE


def test_a_held_lock_is_reported_when_the_ceiling_is_zero(tmp_path: Path) -> None:
    lock = tmp_path / "lock-frontend"
    lock.write_text("", encoding="utf-8")
    holder = Holder(lock)
    try:
        free, _ = wait_for_lock(lock, timeout=0.0, interval=0.05)
        assert free is False
        assert main(["--lock", str(lock), "--timeout", "0", "--interval", "0.05"]) == EXIT_HELD
    finally:
        holder.release()


def test_the_wait_ends_when_the_holder_exits(tmp_path: Path) -> None:
    lock = tmp_path / "lock-frontend"
    lock.write_text("", encoding="utf-8")
    holder = Holder(lock)

    def release_soon() -> None:
        time.sleep(0.5)
        holder.release()

    releaser = threading.Thread(target=release_soon)
    releaser.start()
    try:
        free, _ = wait_for_lock(lock, timeout=10.0, interval=0.05)
        assert free is True
    finally:
        releaser.join(timeout=10)
        holder.release()


# meiva:note
# The wait is advisory by contract: a lock that will not clear is a warning, never a step
# failure, because the cached .deb path can still install what the mirror could not deliver.
# Pinning it here keeps a future edit from turning the diagnosis back into a hard stop on a
# job that used to pass (2026-10-22: e2e shards failed on exactly that).
# meiva:link scripts/provision/docs/apt-lock.md
def test_the_lock_wait_never_fails_a_step_by_itself() -> None:
    wrapper = _REPO_ROOT / "scripts/provision/wait_apt_lock.sh"
    text = wrapper.read_text(encoding="utf-8")
    assert "::error::" not in text, "the advisory wait must not annotate a job error"
    assert "::warning::" in text

    fatal: list[str] = []
    for action in _ACTIONS:
        for line in action.read_text(encoding="utf-8").splitlines():
            if "wait_apt_lock.sh" not in line:
                continue
            if "|| exit" in line or line.rstrip().endswith("&& exit 1"):
                fatal.append(line.strip())
    assert fatal == [], f"these waits abort the step instead of falling through: {fatal}"
