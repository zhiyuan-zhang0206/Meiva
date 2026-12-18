# meiva:note
# Fork one login shell as the pty-sessions daemon does, make it create the file named by argv[1] and
# exit, then exit with the shell's status. A test runs this as its own process, because pytest refuses
# `os.execve` inside the test process, and starts it under the unit umask like the daemon's launchd job.

from __future__ import annotations

import os
import select
import sys
import time
from pathlib import Path

from services.agent_runner.pty_sessions import session


def main(target: Path) -> int:
    env = {"HOME": str(target.parent), "PATH": os.environ["PATH"], "TERM": "dumb"}
    pid, master = session.fork_shell(str(target.parent), env, 80, 24)
    _ = os.write(master, f"touch {target.name}; exit\n".encode())
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        ready, _, _ = select.select([master], [], [], 0.5)
        if ready:
            try:
                if not os.read(master, 4096):
                    break
            except OSError:
                break
    _, status = os.waitpid(pid, 0)
    return os.WEXITSTATUS(status)


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
