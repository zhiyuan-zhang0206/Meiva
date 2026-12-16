# meiva:note
# The pure parts of a background run: the line a closing run executes, read through a real bash, and the log ring a new run's output path allocation prunes. A run's session and its completion notice are the agent host's, tested with the host.
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path

from meiva.shell import background, log_ring
from meiva.shell.background_plan import EXIT_TAIL_BYTES, Notice, notified_line


def test_closing_run_waits_for_its_log_to_catch_up(tmp_path: Path) -> None:
    # meiva:note
    # The session holds the only copy of a closing run's log until the writer drains the pipe, and the session's process group is killed the moment the shell exits. A writer that is still starting up makes the ordering visible on any host: if the shell can return before its writer drains, the log is still missing the command's own lines at that instant, so the read below fails without the wait and succeeds with it.
    slow_bin = tmp_path / "bin"
    slow_bin.mkdir()
    slow_tee = slow_bin / "tee"
    slow_tee.write_text('#!/bin/sh\nsleep 0.3\nexec /usr/bin/tee "$@"\n')
    slow_tee.chmod(0o755)
    fake_cli = tmp_path / "fake-meiva"
    fake_cli.write_text("#!/bin/sh\nexit 0\n")
    fake_cli.chmod(0o755)
    log = tmp_path / "run.log"
    line = notified_line(
        "echo long-bg; exit 3",
        Notice(agent_id=5, label="Background command 'long-bg'", source="shell:1", cli=fake_cli),
        output_path=log,
    )
    # meiva:note
    # The interpreter is fixed and the line is the one the plan generated, so the subprocess call runs nothing a caller supplied.
    proc = subprocess.Popen(  # noqa: S603
        ["/bin/bash", "-c", line],
        env={**os.environ, "PATH": f"{slow_bin}:{os.environ['PATH']}"},
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert proc.wait(timeout=30) == 3
        assert log.read_text() == "long-bg\n[exit 3]\n"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def _seed_logs(directory: Path, count: int, *, first_id: int = 0) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    base = time.time() - 3600
    for i in range(count):
        path = directory / f"{first_id + i}_seed.log"
        path.write_text("old")
        path.with_suffix(".sh").write_text("not started")
        os.utime(path, (base + i, base + i))


def test_allocating_a_path_touches_it_and_prunes_the_ring(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    _seed_logs(logs, log_ring.OUTPUT_KEEP + 5)

    path = background.allocate_output_path(999, "fresh", log_dir=logs, live=frozenset())

    assert path == logs / "999_fresh.log"
    assert path.exists()
    remaining = list(logs.glob("*.log"))
    assert len(remaining) <= log_ring.OUTPUT_KEEP
    assert path in remaining
    assert {p.stem for p in logs.glob("*.sh")} <= {p.stem for p in remaining}


def test_allocating_a_path_never_evicts_the_log_of_a_live_session(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    _seed_logs(logs, log_ring.OUTPUT_KEEP + 5, first_id=100)
    live_log = logs / "7_cron.log"
    live_log.write_text("standing watcher")
    live_launch = live_log.with_suffix(".sh")
    live_launch.write_text("still needed")
    oldest = time.time() - 7200
    os.utime(live_log, (oldest, oldest))

    background.allocate_output_path(999, "fresh", log_dir=logs, live={7})

    assert live_log.exists()
    assert live_launch.exists()


def test_the_exit_marker_wait_reads_a_bounded_tail() -> None:
    assert len("[exit 255]\n") <= EXIT_TAIL_BYTES
