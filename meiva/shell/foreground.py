# meiva:note
# A foreground command that can move to the background while it runs. It leads its own process
# group from the start, because the group of the process that starts it is killed when an execution
# ends and a running process cannot be moved out of a group. Its output goes to files, which a
# later reader can follow, and its life is tied to a lifeline (`command_plan.keeper_script`).
# meiva:link meiva/shell/docs/auto-background.md
from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
from collections.abc import Mapping
from pathlib import Path

import psutil

from base.clock import Deadline, Timers
from base.host.env.lifecycle import spawn
from base.host.env.process_lifecycle import ProcessKind, StopReason, stop_plan
from base.paths.scratch import ScratchSpace
from meiva.shell import background, command_plan
from meiva.shell.sessions import HostShellSessions, SessionHost

_FOLLOWER = Path(__file__).with_name("follow.py")


# meiva:note
# Members of the process group `pgid`, from the process table.
def _group_size(pgid: int) -> int:
    size = 0
    for pid in psutil.pids():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            size += os.getpgid(pid) == pgid
    return size


class ForegroundCommand:
    def __init__(self, process: subprocess.Popen[bytes], directory: Path, lifeline: int) -> None:
        self._process = process
        self._directory = directory
        self._lifeline = lifeline

    @property
    def pid(self) -> int:
        return self._process.pid

    @classmethod
    def start(
        cls, cmd: str, *, cwd: str, env: Mapping[str, str], scratch: ScratchSpace
    ) -> ForegroundCommand:
        directory = scratch.mint(prefix=command_plan.SCRATCH_PREFIX)
        lifeline = -1
        try:
            fifo = directory / command_plan.LIFELINE_FILE
            os.mkfifo(fifo, 0o600)
            # meiva:note
            # Opened for both directions: a write-only open would wait for a reader.
            lifeline = os.open(fifo, os.O_RDWR)
            _ = (directory / command_plan.COMMAND_FILE).write_bytes(os.fsencode(cmd))
            grace_s = stop_plan(ProcessKind.SHELL_COMMAND, StopReason.STOP).grace_s
            with (
                fifo.open("rb") as reader,
                (directory / command_plan.STDOUT_FILE).open("wb") as stdout,
                (directory / command_plan.STDERR_FILE).open("wb") as stderr,
            ):
                process = spawn(
                    ProcessKind.SHELL_COMMAND,
                    command_plan.keeper_argv(directory, grace_s),
                    env=env,
                    cwd=cwd,
                    stdin=reader.fileno(),
                    stdout=stdout,
                    stderr=stderr,
                )
        except BaseException:
            if lifeline >= 0:
                os.close(lifeline)
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return cls(process, directory, lifeline)

    # meiva:note
    # The exit code, or None when the command still runs after `seconds`.
    def wait(self, seconds: float) -> int | None:
        try:
            return self._process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            return None

    def output(self) -> tuple[str, str]:
        stdout, stderr = (
            (self._directory / name).read_text(encoding="utf-8", errors="replace")
            for name in (command_plan.STDOUT_FILE, command_plan.STDERR_FILE)
        )
        return stdout, stderr

    # meiva:note
    # After the command ended. What it left running in its group keeps the lifeline, so it lives
    # until this process ends, as a child of this process's own group does. Otherwise only the
    # lifeline's reader is left; it still pins the group id, so the group can be signalled.
    def finish(self) -> None:
        if _group_size(self.pid) > 1:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, signal.SIGKILL)
        os.close(self._lifeline)
        shutil.rmtree(self._directory, ignore_errors=True)

    # meiva:note
    # Stop a running command by closing the lifeline, and wait for it within its stop plan.
    def stop(self) -> None:
        os.close(self._lifeline)
        plan = stop_plan(ProcessKind.SHELL_COMMAND, StopReason.STOP)
        with contextlib.suppress(subprocess.TimeoutExpired):
            _ = self._process.wait(timeout=plan.grace_s + plan.kill_wait_s)

    # meiva:note
    # Move the running command into a managed background session and return the session's id and
    # log. This process lets go of the lifeline only once the session's follower holds it.
    def move_to_background(
        self,
        shell: HostShellSessions,
        *,
        cmd: str,
        cwd: str,
        ttl_s: float,
        python_executable: str,
        host: SessionHost,
        timers: Timers,
    ) -> tuple[int, str]:
        session_id, output_path = background.start_host(
            shell.host_client(),
            cmd=command_plan.follow_line(python_executable, _FOLLOWER, self._directory, self.pid),
            name=command_plan.command_label(cmd),
            cwd=Path(cwd),
            timeout=ttl_s,
            notify=None,
            python_executable=python_executable,
            host=host,
        )
        deadline = Deadline.after(timers, command_plan.ADOPT_TIMEOUT_S)
        while not (self._directory / command_plan.ADOPTED_FILE).exists():
            if timers.monotonic() >= deadline.at:
                shell.kill(session_id)
                raise RuntimeError(f"background shell {session_id} did not take the command over")
            timers.sleep(command_plan.ADOPT_POLL_S)
        os.close(self._lifeline)
        return session_id, output_path
