# meiva:note
# The program a background session runs to take over a command that is already running: it copies
# the command's output to its own stdout until the command ends and exits with the command's code.
# It holds the command's lifeline open the whole time, so closing the session, which kills this
# process, stops the command too. Run as a file by an isolated interpreter: standard library only.
# meiva:link meiva/shell/docs/auto-background.md
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import BinaryIO

_POLL_S = 0.2
_CHUNK = 65536

# meiva:note
# What a shell reports for SIGKILL: a keeper that vanished without leaving a code was killed.
_KILLED = 137


def _exit_code(directory: Path) -> int | None:
    try:
        return int((directory / "code").read_text())
    except FileNotFoundError:
        return None


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _copy(source: BinaryIO, target: BinaryIO) -> None:
    while chunk := source.read(_CHUNK):
        _ = target.write(chunk)


# meiva:note
# Each pass asks whether the keeper runs, then for its code, then copies: a code seen after the
# keeper was gone is final, and output copied after the code was seen is complete.
def follow(directory: Path, pid: int) -> int:
    lifeline = os.open(directory / "lifeline", os.O_RDWR)
    (directory / "adopted").touch()
    out = sys.stdout.buffer
    try:
        with (
            (directory / "stdout").open("rb") as first,
            (directory / "stderr").open("rb") as second,
        ):
            while True:
                running = _running(pid)
                code = _exit_code(directory)
                for stream in (first, second):
                    _copy(stream, out)
                out.flush()
                if code is not None:
                    return code
                if not running:
                    return _KILLED
                time.sleep(_POLL_S)
    finally:
        os.close(lifeline)


if __name__ == "__main__":
    sys.exit(follow(Path(sys.argv[1]), int(sys.argv[2])))
