from __future__ import annotations

import os
import subprocess

import psutil
import pytest

from base.native_process.ownership import process_argv, process_environment


class _RacingProcess:
    def __init__(self, cause: BaseException | None) -> None:
        self._cause = cause

    def _leak(self) -> SystemError:
        error = SystemError(
            "<built-in function proc_cmdline> returned a result with an exception set"
        )
        error.__cause__ = self._cause
        return error

    def cmdline(self) -> list[str]:
        raise self._leak()

    def environ(self) -> dict[str, str]:
        raise self._leak()


def test_a_leaked_system_error_from_the_c_boundary_surfaces_as_its_os_error() -> None:
    cause = PermissionError(13, "force permission denied")
    process = _RacingProcess(cause)

    with pytest.raises(PermissionError) as argv_error:
        _ = process_argv(process)
    with pytest.raises(PermissionError) as environ_error:
        _ = process_environment(process)

    assert argv_error.value is cause
    assert environ_error.value is cause


def test_a_system_error_without_an_os_cause_is_not_swallowed() -> None:
    with pytest.raises(SystemError):
        _ = process_argv(_RacingProcess(None))


def test_a_readable_process_returns_its_real_argv_and_environment() -> None:
    child = subprocess.Popen(
        ["sleep", "30"],
        env={**os.environ, "MEIVA_PROCARGS_CANARY": "expected"},
    )
    try:
        process = psutil.Process(child.pid)
        assert process_argv(process) == ["sleep", "30"]
        assert process_environment(process)["MEIVA_PROCARGS_CANARY"] == "expected"
    finally:
        child.kill()
        _ = child.wait()
