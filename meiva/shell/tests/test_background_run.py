# meiva:note
# The pure parts of a background run: the line a closing run executes, read through a real bash, and the log ring a new run's output path allocation prunes. A run's session and its completion notice are the agent host's, tested with the host.
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from pathlib import Path

import pytest

from meiva.shell import background, log_ring
from meiva.shell.background_plan import EXIT_TAIL_BYTES


def test_closing_run_waits_for_its_log_to_catch_up(tmp_path: Path) -> None:
    # meiva:note
    # The session holds the only copy of a closing run's log until the writer drains the pipe, and the session's process group is killed the moment the shell exits. A writer that is still starting up makes the ordering visible on any host: if the shell can return before its writer drains, the log is still missing the command's own lines at that instant, so the read below fails without the wait and succeeds with it.
    slow_bin = tmp_path / "bin"
    slow_bin.mkdir()
    slow_tee = slow_bin / "tee"
    slow_tee.write_text('#!/bin/sh\nsleep 0.3\nexec /usr/bin/tee "$@"\n')
    slow_tee.chmod(0o755)
    log = tmp_path / "run.log"
    line = _line("echo long-bg; exit 3", log, completion_token=None)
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


_RECEIPT = "tok"
_RECEIPT_WITH_QUOTE = "tok'en"


def _line(
    cmd: str, log: Path, *, completion_token: str | None, python: str = "/usr/bin/python3"
) -> str:
    return background.host_background_line(
        cmd,
        output_path=log,
        python_executable=python,
        checkout=Path("/checkout dir"),
        sdk_socket=Path("/run/sdk.sock"),
        agent_uuid="11111111-2222-3333-4444-555555555555",
        session_id=7,
        completion_token=completion_token,
    )


def test_the_line_refuses_a_multiline_command(tmp_path: Path) -> None:
    for cmd in ("a\nb", "a\rb"):
        with pytest.raises(ValueError, match="single line"):
            _line(cmd, tmp_path / "x.log", completion_token=None)


def test_without_a_completion_token_the_line_only_tees_and_exits(tmp_path: Path) -> None:
    log = tmp_path / "x.log"
    line = _line("make build", log, completion_token=None)
    assert line.startswith(
        f"exec 3> >(tee {log}); ( make build ) >&3 2>&1; _ec=$?; "
        f"printf '[exit %s]\\n' \"$_ec\" >&3; exec 3>&-; _polls=0; while "
    )
    assert f"$(tail -c {EXIT_TAIL_BYTES} {log} 2>/dev/null)" in line
    assert "break;; esac; sleep " in line
    assert "complete_background_shell" not in line
    assert line.endswith("; done; exit $_ec")


def test_a_completion_token_adds_the_host_notice_after_the_log_wait(tmp_path: Path) -> None:
    line = _line("make build", tmp_path / "x.log", completion_token=_RECEIPT_WITH_QUOTE)
    assert line.index("_polls=0") < line.index("complete_background_shell")
    assert "PYTHONPATH='/checkout dir':${PYTHONPATH:-} /usr/bin/python3 -c" in line
    assert '/run/sdk.sock 7 "$_ec" 11111111-2222-3333-4444-555555555555 ' in line
    assert "'tok'\"'\"'en'" in line
    assert line.endswith("|| true; exit $_ec")


def test_the_notice_receives_the_exit_code_in_a_real_bash(tmp_path: Path) -> None:
    recorded = tmp_path / "argv"
    fake_python = tmp_path / "python"
    fake_python.write_text(f'#!/bin/sh\nshift 2\nprintf "%s\\n" "$@" > {recorded}\n')
    fake_python.chmod(0o755)
    log = tmp_path / "run.log"
    line = _line("echo hi; exit 4", log, completion_token=_RECEIPT, python=str(fake_python))
    # meiva:note
    # The interpreter is fixed and the line is the one the plan generated, so the subprocess call runs nothing a caller supplied.
    proc = subprocess.run(["/bin/bash", "-c", line], check=False, timeout=30)  # noqa: S603
    assert proc.returncode == 4
    assert log.read_text() == "hi\n[exit 4]\n"
    assert recorded.read_text().split() == [
        "/run/sdk.sock",
        "7",
        "4",
        "11111111-2222-3333-4444-555555555555",
        "tok",
    ]


def _seed_logs(directory: Path, count: int, *, first_id: int = 0) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    base = directory.stat().st_mtime - 3600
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
    oldest = live_log.stat().st_mtime - 7200
    os.utime(live_log, (oldest, oldest))

    background.allocate_output_path(999, "fresh", log_dir=logs, live={7})

    assert live_log.exists()
    assert live_launch.exists()


def test_the_exit_marker_wait_reads_a_bounded_tail() -> None:
    assert len("[exit 255]\n") <= EXIT_TAIL_BYTES
