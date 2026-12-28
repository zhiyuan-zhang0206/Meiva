# meiva:note
# An exec child that arms the host-death watch: ``_host_death_child.py ROLE OUT_FILE``.
#
# ROLE is ``leader``, or ``closing-leader`` for one whose code closes every inherited descriptor and
# gives the watch the time to act on it. The leader writes ``<member pid> <repr of what it reads from stdin>`` to OUT_FILE, then sleeps
# together with one member of its process group.

import os
import pathlib
import subprocess
import sys
import threading
import time

from meiva_harness.agent.execution import child

if sys.argv[1] == "member":
    time.sleep(60)
else:
    child.die_with_host()
    if sys.argv[1] == "closing-leader":
        os.closerange(3, 64)
        (watch,) = (t for t in threading.enumerate() if t is not threading.main_thread())
        watch.join(1)
    member = subprocess.Popen([sys.executable, "-I", __file__, "member"])  # noqa: S603
    pathlib.Path(sys.argv[2]).write_text(f"{member.pid} {sys.stdin.read()!r}")
    time.sleep(60)
