"""Fork shells from a process whose loop handles SIGTERM and SIGINT, and signal each at once.

A process of its own, because pytest refuses the child's exec. Prints how many of the
signals, each meant for a new shell, this process's own loop took for a stop request.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import time

from meiva_meta_harness.pty_sessions import session

_SHELLS = 10
_SETTLE_S = 0.3


async def _signal_new_shells(home: str, *, by_terminal: bool) -> int:
    taken: list[int] = []
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, taken.append, signum)
    for _ in range(_SHELLS):
        before = len(taken)
        pid, master = session.fork_shell(home, {"HOME": home, "TERM": "dumb"}, 80, 24)
        if by_terminal:
            _ = os.write(master, b"\x03")
        else:
            os.kill(pid, signal.SIGTERM)
        ended = 0
        deadline = time.monotonic() + _SETTLE_S
        while len(taken) == before and not ended and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
            ended, _ = os.waitpid(pid, os.WNOHANG)
        if not ended:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            os.close(master)
            _ = os.waitpid(pid, 0)
        else:
            os.close(master)
    return len(taken)


if __name__ == "__main__":
    taken = asyncio.run(_signal_new_shells(sys.argv[1], by_terminal=sys.argv[2] == "terminal"))
    _ = sys.stdout.write(f"{taken}\n")
