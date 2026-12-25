"""Spawn one real PTY login shell outside pytest's execve guard and report OS nice values."""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import signal
import sys
import time

from meiva_meta_harness.pty_sessions import session


def main() -> None:
    cwd = sys.argv[1]
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    env = {"HOME": cwd, "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "dumb"}
    pid, master = session.fork_shell(cwd, env, 80, 24)
    try:
        _ = os.write(master, b'printf "__NI__%s__END__\\n" "$(ps -o ni= -p $$)"\r')
        deadline = time.monotonic() + 10.0
        output = b""
        match: re.Match[bytes] | None = None
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if not ready:
                continue
            chunk = os.read(master, 4096)
            if not chunk:
                break
            output += chunk
            match = re.search(rb"__NI__\s*(-?\d+)\s*__END__", output)
            if match is not None:
                break
        if match is None:
            raise RuntimeError(output.decode("utf-8", errors="replace"))
        report = json.dumps(
            {
                "parent_before": parent_before,
                "parent_after": os.getpriority(os.PRIO_PROCESS, 0),
                "child_os_nice": os.getpriority(os.PRIO_PROCESS, pid),
                "shell_nice": int(match.group(1)),
            }
        )
        _ = sys.stdout.write(report + "\n")
        _ = sys.stdout.flush()
    finally:
        os.close(master)
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            _ = os.waitpid(pid, 0)


if __name__ == "__main__":
    main()
