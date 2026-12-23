"""The Agent Host process ends when its serving ends, whatever the executor still runs.

A host failed (SQLite could not open files at launchd's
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

import pytest

from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock

_ROOT = Path(__file__).resolve().parents[5]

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
    assert "Agent Host stopped: OperationalError: unable to open database file." in result.stderr
    assert "sqlite3.OperationalError: unable to open database file" in result.stderr


# A Host that cannot start says why on stderr, in one line and without what it refused.
def _start(home: Path) -> str:
    result = subprocess.run(  # noqa: S603 — this interpreter, the Host's own entry
        [
            sys.executable,
            "-m",
            "meiva_meta_harness.deploy_tools.composition.host_runtime",
            "--home",
            str(home),
            "--config",
            str(home / "host.json"),
        ],
        cwd=_ROOT,
        env=os.environ | {"PYTHONPATH": str(_ROOT), "HOME": str(home.parent)},
        capture_output=True,
        text=True,
        timeout=_EXIT_DEADLINE_S,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    [line] = result.stderr.splitlines()
    assert line.startswith("Agent Host stopped: ")
    return line


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path.resolve() / "host"
    home.mkdir(mode=0o700)
    return home


def test_a_second_host_names_the_first_and_what_to_do(home: Path) -> None:
    held = HeldInstanceLock(home)
    try:
        line = _start(home)
    finally:
        held.close()
    assert f"process {os.getpid()} already serves this home" in line
    assert "stop it or use another home" in line
    log = home / "logs" / "host.jsonl"
    assert line.endswith(f"Details: {log}")
    assert "AlreadyRunningError" in log.read_text(encoding="utf-8")


def test_a_home_that_does_not_exist_is_named(home: Path) -> None:
    missing = home / "missing"
    assert str(missing) in _start(missing)


def test_a_config_that_is_not_json_is_refused_without_quoting_it(home: Path) -> None:
    config = home / "host.json"
    _ = config.write_text("{sk-misplaced-key", encoding="utf-8")
    config.chmod(0o600)
    line = _start(home)
    assert "Invalid JSON" in line and f"in {config}" in line
    assert "sk-misplaced-key" not in line


def _fail_beside_a_roster_read() -> None:
    """The child: a serving task fails while a roster read still runs in the default executor."""
    import asyncio
    import logging
    import sqlite3
    import time
    from functools import partial

    from base.host.exit_codes import hard_exit
    from meiva_meta_harness.agent_host.lifecycle.fatal import report_fatal
    from meiva_meta_harness.deploy_tools.composition.host_runtime import run_to_exit_code

    async def serving() -> None:
        _ = asyncio.get_running_loop().run_in_executor(None, time.sleep, _ROSTER_READ_S)
        await asyncio.sleep(0)
        raise sqlite3.OperationalError("unable to open database file")

    logging.basicConfig(level=logging.INFO)
    code = run_to_exit_code(serving(), partial(report_fatal, log_file=Path("host.jsonl")))
    hard_exit(code)


if __name__ == "__main__":
    _fail_beside_a_roster_read()
