"""The Agent Host process ends when its serving ends, whatever the executor still runs.

On 2026-12-18 company-air's host failed (SQLite could not open files at launchd's
256-descriptor limit), closed every listener, and its `asyncio.run` exit then waited on roster
reads still running in the default executor: up to CPython's 300-second join, then an
unbounded interpreter join. Run as a script, this file is the child: it leaves through the
production `run_to_exit_code` and `hard_exit` while a 600-second executor job runs, so the old
shape fails the test by its deadline.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[6]

# Far below CPython's 300-second executor join, far above the import of the host entry.
_EXIT_DEADLINE_S = 120

# Longer than any test deadline: the exit must not wait for it.
_ROSTER_READ_S = 600.0


def test_a_failed_host_exits_without_waiting_for_executor_work() -> None:
    result = subprocess.run(  # noqa: S603 — this interpreter, this file as the child
        [sys.executable, __file__],
        cwd=_ROOT,
        env=os.environ | {"PYTHONPATH": str(_ROOT)},
        capture_output=True,
        text=True,
        timeout=_EXIT_DEADLINE_S,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert "Agent Host serving failed" in result.stderr
    assert "sqlite3.OperationalError: unable to open database file" in result.stderr


def test_run_to_exit_code_returns_what_serving_returned_or_nothing_when_it_failed() -> None:
    import asyncio
    import sqlite3

    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
        run_to_exit_code,
    )

    async def served() -> bool:
        await asyncio.sleep(0)
        return True

    async def failed() -> bool:
        await asyncio.sleep(0)
        raise sqlite3.OperationalError("unable to open database file")

    assert run_to_exit_code(served()) == (0, True)
    assert run_to_exit_code(failed()) == (1, None)


def _fail_beside_a_roster_read() -> None:
    """The child: a serving task fails while a roster read still runs in the default executor."""
    import asyncio
    import logging
    import sqlite3
    import time

    from base.host.exit_codes import hard_exit
    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
        run_to_exit_code,
    )

    async def serving() -> None:
        _ = asyncio.get_running_loop().run_in_executor(None, time.sleep, _ROSTER_READ_S)
        await asyncio.sleep(0)
        raise sqlite3.OperationalError("unable to open database file")

    logging.basicConfig(level=logging.INFO)
    code, _ = run_to_exit_code(serving())
    hard_exit(code)


if __name__ == "__main__":
    _fail_beside_a_roster_read()
