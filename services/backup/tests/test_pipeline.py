from __future__ import annotations

import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from services.backup.pipeline import (
    PipeProgress,
    PipeStage,
    is_openssl_pipe_close,
    low_priority_command,
    run_pipe,
)


def _stage_script(mode: str, *args: str) -> list[str]:
    return [sys.executable, __file__, mode, *args]


def _run_child(argv: list[str]) -> int:
    mode = argv[1]
    if mode == "print-nice":
        sys.stdout.write(f"{os.getpriority(os.PRIO_PROCESS, 0)}\n")
        sys.stdout.flush()
        return 0
    if mode == "produce":
        sys.stdout.buffer.write(argv[2].encode("utf-8"))
        sys.stdout.buffer.flush()
        return int(argv[3])
    if mode == "produce-bytes":
        sys.stdout.buffer.write(b"x" * int(argv[2]))
        sys.stdout.buffer.flush()
        return 0
    if mode == "fail-immediately":
        return int(argv[2])
    if mode == "consume":
        out = Path(argv[2])
        out.write_bytes(sys.stdin.buffer.read())
        return int(argv[3])
    if mode == "slow-write":
        out = Path(argv[2])
        data = sys.stdin.buffer.read()
        chunk = max(1, len(data) // 10)
        for offset in range(0, len(data), chunk):
            with out.open("ab") as fh:
                fh.write(data[offset : offset + chunk])
            time.sleep(0.08)
        return 0
    if mode == "hang":
        marker = Path(argv[2])
        time.sleep(30)
        marker.write_text("finished", encoding="utf-8")
        return 0
    if mode == "noisy-up":
        sys.stderr.buffer.write(b"U" * (160 * 1024))
        sys.stderr.buffer.flush()
        sys.stdout.buffer.write(b"payload")
        sys.stdout.buffer.flush()
        return 0
    if mode == "noisy-down":
        sys.stderr.buffer.write(b"D" * (160 * 1024))
        sys.stderr.buffer.flush()
        _ = sys.stdin.buffer.read()
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_run_child(sys.argv))


def test_low_priority_command_adapts_to_platform_and_available_binaries() -> None:
    cmd = ["/opt/bin/pg_dump", "--format=custom"]

    def both(name: str) -> str | None:
        return {"ionice": "/usr/bin/ionice", "nice": "/usr/bin/nice"}.get(name)

    def nice_only(name: str) -> str | None:
        return {"nice": "/usr/bin/nice"}.get(name)

    def neither(_name: str) -> str | None:
        return None

    assert low_priority_command(cmd, linux=True, which=both) == [
        "/usr/bin/ionice",
        "-c",
        "3",
        "-t",
        "/usr/bin/nice",
        "-n",
        "19",
        *cmd,
    ]
    assert low_priority_command(cmd, linux=False, which=both) == [
        "/usr/bin/nice",
        "-n",
        "19",
        *cmd,
    ]
    assert low_priority_command(cmd, linux=True, which=nice_only) == [
        "/usr/bin/nice",
        "-n",
        "19",
        *cmd,
    ]
    assert low_priority_command(cmd, linux=True, which=neither) == cmd


def test_low_priority_command_executes_with_empty_env_and_lowers_nice() -> None:
    wrapped = low_priority_command(_stage_script("print-nice"))
    proc = subprocess.run(  # noqa: S603
        wrapped,
        env={},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    if "-n" in wrapped and "19" in wrapped:
        assert int(proc.stdout.strip()) >= 19
    if "-c" in wrapped:
        idx = wrapped.index("-c")
        assert wrapped[idx : idx + 3] == ["-c", "3", "-t"]


def test_run_pipe_streams_bytes_and_reports_zero_exit(tmp_path: Path) -> None:
    out = tmp_path / "out.bin"
    result = run_pipe(
        PipeStage(_stage_script("produce", "streamed-bytes", "0"), {}),
        PipeStage(_stage_script("consume", str(out), "0"), {}),
        timeout_s=30.0,
    )

    assert result.upstream_returncode == 0
    assert result.downstream_returncode == 0
    assert result.downstream_failed_first is False
    assert out.read_bytes() == b"streamed-bytes"


def test_run_pipe_reports_upstream_failure_even_when_downstream_exits_zero(tmp_path: Path) -> None:
    out = tmp_path / "out.bin"
    result = run_pipe(
        PipeStage(_stage_script("produce", "", "7"), {}),
        PipeStage(_stage_script("consume", str(out), "0"), {}),
        timeout_s=30.0,
    )

    assert result.upstream_returncode == 7
    assert result.downstream_returncode == 0
    assert result.downstream_failed_first is False


def test_run_pipe_stops_stuck_upstream_when_downstream_exits_nonzero(tmp_path: Path) -> None:
    marker = tmp_path / "upstream-finished"
    result = run_pipe(
        PipeStage(_stage_script("hang", str(marker)), {}),
        PipeStage(_stage_script("fail-immediately", "5"), {}),
        timeout_s=30.0,
    )

    assert result.downstream_returncode == 5
    assert result.downstream_failed_first is True
    assert result.upstream_returncode != 0
    assert not marker.exists()


def test_run_pipe_drains_large_stderr_from_both_stages_without_deadlock() -> None:
    result = run_pipe(
        PipeStage(_stage_script("noisy-up"), {}),
        PipeStage(_stage_script("noisy-down"), {}),
        timeout_s=30.0,
    )

    assert result.upstream_returncode == 0
    assert result.downstream_returncode == 0
    assert result.upstream_stderr == b"U" * (160 * 1024)
    assert result.downstream_stderr == b"D" * (160 * 1024)


def test_run_pipe_timeout_kills_and_reaps_both_stages(tmp_path: Path) -> None:
    up_marker = tmp_path / "up-finished"
    down_marker = tmp_path / "down-finished"
    lines: list[str] = []

    with pytest.raises(subprocess.TimeoutExpired):
        run_pipe(
            PipeStage(_stage_script("hang", str(up_marker)), {}),
            PipeStage(_stage_script("hang", str(down_marker)), {}),
            timeout_s=0.6,
            progress=PipeProgress(label="pipe", sink=lines.append, interval_s=0.2),
        )

    assert lines[0].startswith("pipe started")
    assert not up_marker.exists()
    assert not down_marker.exists()


def test_run_pipe_emits_growing_byte_heartbeats(tmp_path: Path) -> None:
    out = tmp_path / "out.partial"
    out.write_bytes(b"")
    lines: list[str] = []

    result = run_pipe(
        PipeStage(_stage_script("produce-bytes", str(256 * 1024)), {}),
        PipeStage(_stage_script("slow-write", str(out)), {}),
        timeout_s=30.0,
        progress=PipeProgress(label="pg_dump", sink=lines.append, size_path=out, interval_s=0.15),
    )

    assert result.upstream_returncode == 0
    assert result.downstream_returncode == 0
    assert lines[0] == "pg_dump started (bounded at 0 min)"
    beats = lines[1:]
    assert len(beats) >= 2
    assert all(beat.startswith("pg_dump ") and " MiB written" in beat for beat in beats)
    sizes = [float(beat.split(", ")[1].split(" ")[0]) for beat in beats]
    assert sizes == sorted(sizes)
    assert sizes[-1] > 0


def test_is_openssl_pipe_close_recognizes_sigpipe_and_epipe_output_error() -> None:
    assert is_openssl_pipe_close(-signal.SIGPIPE, b"") is True
    assert is_openssl_pipe_close(1, b"error writing output file\n") is True
    assert is_openssl_pipe_close(1, b"bad decrypt\n") is False
    assert is_openssl_pipe_close(0, b"") is False


def test_run_pipe_selector_error_kills_and_reaps_both_children_without_fd_leak(
    tmp_path: Path,
) -> None:
    up_marker = tmp_path / "up-finished"
    down_marker = tmp_path / "down-finished"
    proc = psutil.Process()
    before_pids = {child.pid for child in proc.children(recursive=True)}
    before_fds = proc.num_fds()

    def broken_selector() -> selectors.BaseSelector:
        raise OSError("selector init failed")

    with pytest.raises(OSError, match="selector init failed"):
        run_pipe(
            PipeStage(_stage_script("hang", str(up_marker)), {}),
            PipeStage(_stage_script("hang", str(down_marker)), {}),
            timeout_s=10.0,
            selector_factory=broken_selector,
        )

    assert not up_marker.exists()
    assert not down_marker.exists()
    leftovers = [child for child in proc.children(recursive=True) if child.pid not in before_pids]
    assert leftovers == []
    assert proc.num_fds() <= before_fds


def test_run_pipe_timeout_kills_both_children_before_waiting_on_either(tmp_path: Path) -> None:
    up_marker = tmp_path / "up-finished"
    down_marker = tmp_path / "down-finished"
    events: list[tuple[str, int]] = []

    class _TracedPopen(subprocess.Popen[bytes]):
        def kill(self) -> None:
            events.append(("kill", self.pid))
            super().kill()

        def wait(self, timeout: float | None = None) -> int:
            events.append(("wait", self.pid))
            return super().wait(timeout=timeout)

    with pytest.raises(subprocess.TimeoutExpired):
        run_pipe(
            PipeStage(_stage_script("hang", str(up_marker)), {}),
            PipeStage(_stage_script("hang", str(down_marker)), {}),
            timeout_s=0.3,
            popen=_TracedPopen,
        )

    assert len(events) >= 4
    assert [action for action, _ in events[:2]] == ["kill", "kill"]
    assert [action for action, _ in events[2:4]] == ["wait", "wait"]
    killed_pids = {pid for _, pid in events[:2]}
    waited_pids = {pid for _, pid in events[2:4]}
    assert len(killed_pids) == 2
    assert killed_pids == waited_pids
    assert not up_marker.exists()
    assert not down_marker.exists()
