from __future__ import annotations

import os
import subprocess
import time

import psutil
import pytest

from base.native_process.os_platform import is_linux
from base.native_process.ownership import OwnedProcess, stable_create_time


# meiva:note
# The drift is taken from the production door, which resolves the platform once for its own host;
# a test that read `is_macos()` here would assert a property of the machine running it.
def _identity_with_drift(offset: float) -> OwnedProcess:
    captured = OwnedProcess.capture(psutil.Process())
    return OwnedProcess(os.getpid(), captured.birth + offset, None)


@pytest.mark.parametrize("offset", [-0.0001, 0.0001])
def test_live_rejects_a_different_native_birth(offset: float) -> None:
    if is_linux():
        with pytest.raises(RuntimeError, match="missing Linux start ticks"):
            _identity_with_drift(offset).live()
    else:
        assert not _identity_with_drift(offset).live()


def test_birth_matches_exposes_the_same_rule() -> None:
    process = psutil.Process()
    native = OwnedProcess.capture(process)
    assert native.birth_matches(process)
    changed = OwnedProcess(
        native.pid,
        native.birth + 0.0001,
        native.starttime + 1 if native.starttime is not None else None,
    )
    assert not changed.birth_matches(process)


# meiva:note
# A child that is still running, and the identity captured from it while it was.
def _running_child() -> tuple[subprocess.Popen[bytes], OwnedProcess]:
    child = subprocess.Popen(["sleep", "60"])
    return child, OwnedProcess.capture(psutil.Process(child.pid))


def test_a_running_child_is_live_and_a_reaped_one_is_not() -> None:
    child, identity = _running_child()
    try:
        assert identity.live()
    finally:
        child.kill()
        child.wait()

    assert not identity.live()


def test_an_exited_child_not_yet_reaped_is_not_live() -> None:
    child, identity = _running_child()
    try:
        child.kill()
        deadline = time.monotonic() + 5.0
        while psutil.Process(child.pid).status() != psutil.STATUS_ZOMBIE:
            assert time.monotonic() < deadline, "the killed child never became a zombie"
            time.sleep(0.01)

        assert not identity.live()
    finally:
        child.wait()


# meiva:note
# psutil's private per-platform handle, standing in for macOS's monotonic reading.
class _FakeMonotonicProc:
    def __init__(self, value: float) -> None:
        self._value = value

    def create_time(self, *, monotonic: bool = False) -> float:
        if not monotonic:
            raise AssertionError("the public reading is create_time(), not _proc")
        return self._value


# meiva:note
# A process whose two create-time readings differ, so the chosen branch is visible.
class _FakeCreateTimeProcess:
    def __init__(self, *, public: float, monotonic: float) -> None:
        self.pid = os.getpid()
        self._public = public
        self._proc = _FakeMonotonicProc(monotonic)

    def create_time(self) -> float:
        return self._public


def test_the_create_time_branch_follows_the_platform_it_is_given() -> None:
    # meiva:note
    # The system is an argument, not a reading: a record written on macOS is compared through the
    # monotonic value even when this host is Linux (this function used to re-read the
    # host and ignore the system its own caller had already resolved).
    process = _FakeCreateTimeProcess(public=99.0, monotonic=42.0)
    assert stable_create_time(process, macos=True) == 42.0
    assert stable_create_time(process, macos=False) == 99.0


@pytest.mark.requires_host("darwin")
def test_capture_and_verify_span_clock_epochs() -> None:
    # meiva:note
    # psutil's Darwin backend exposes monotonic create_time on the private _proc handle.
    proc = psutil.Process()
    identity = OwnedProcess.capture(proc)
    assert identity.birth == float(
        proc._proc.create_time(monotonic=True)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownArgumentType]
    )
    assert identity.live()
