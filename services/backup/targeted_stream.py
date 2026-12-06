# meiva:link services/backup/scheduler/docs/scheduled-workers.md

import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path


def feed(artifact: str, bytes_per_second: int, argv: list[str]) -> int:
    chunk_size = max(1, min(bytes_per_second // 10, 1 << 20))
    with (
        Path(artifact).open("rb", buffering=0) as source,
        subprocess.Popen(argv, stdin=subprocess.PIPE) as decrypt,  # noqa: S603 -- fixed OpenSSL command
    ):
        assert decrypt.stdin is not None  # noqa: S101
        with suppress(BrokenPipeError), decrypt.stdin as sink:
            while True:
                began = time.monotonic()
                chunk = source.read(chunk_size)
                if not chunk:
                    break
                _ = sink.write(chunk)
                sink.flush()
                time.sleep(max(0.0, len(chunk) / bytes_per_second - (time.monotonic() - began)))
        rc = decrypt.wait()
        if rc == -signal.SIGPIPE:
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)
            signal.raise_signal(signal.SIGPIPE)
        return rc


def restore_and_drain(argv: list[str]) -> int:
    rc = subprocess.run(argv, check=False).returncode  # noqa: S603 -- fixed pg_restore command
    if rc == 0:
        with Path(os.devnull).open("wb") as sink:
            shutil.copyfileobj(sys.stdin.buffer, sink, length=1 << 20)
    return rc


def main(args: list[str]) -> int:
    mode, *argv = args
    match mode:
        case "feed":
            artifact, rate, *command = argv
            return feed(artifact, int(rate), command)
        case "restore":
            return restore_and_drain(argv)
        case _:
            raise ValueError(f"invalid targeted stream mode {mode!r}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
