"""Ask for shells in a process that may not fork any more, and count the descriptors it leaks.

A process of its own, because the limit is the whole process's. Prints one line per outcome.
"""

from __future__ import annotations

import errno
import os
import resource
import sys
from pathlib import Path

from meiva_meta_harness.pty_sessions import session

_ATTEMPTS = 5
_NOBODY = 65534


def _open_descriptors() -> int:
    return len(list(Path("/dev/fd").iterdir()))


def main(home: str) -> None:
    if os.geteuid() == 0:  # the limit does not hold root
        os.setuid(_NOBODY)
    _, hard = resource.getrlimit(resource.RLIMIT_NPROC)
    resource.setrlimit(resource.RLIMIT_NPROC, (1, hard))
    before = _open_descriptors()
    for _ in range(_ATTEMPTS):
        try:
            _ = session.fork_shell(home, {}, 80, 24)
        except OSError as exc:
            _ = sys.stdout.write(f"refused {errno.errorcode[exc.errno or 0]}\n")
    _ = sys.stdout.write(f"leaked {_open_descriptors() - before}\n")


if __name__ == "__main__":
    main(sys.argv[1])
