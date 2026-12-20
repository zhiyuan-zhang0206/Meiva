"""Process fixture whose inherited child observes its stdin closing."""

import os
import subprocess
import sys

read_fd, write_fd = os.pipe()
child = subprocess.Popen(  # noqa: S603 - fixed interpreter and harness module
    [sys.executable, "-I", "-m", "services.meiva_harness", "--spec", sys.argv[1]],
    stdin=read_fd,
)
os.close(read_fd)
_ = sys.stdout.write(f"{child.pid} {os.getpgid(child.pid)} {os.getpgrp()}\n")
sys.stdout.flush()
with os.fdopen(write_fd, "wb", buffering=0) as control:
    control.write(sys.stdin.buffer.readline())
    child.wait()
