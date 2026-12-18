# meiva:note
# A stand-in Execution Host: ``_host_death_host.py OUT_FILE`` launches the exec child, releases
# it, prints its pid, and sleeps.

import subprocess
import sys
import time
from pathlib import Path

from base.native_process.exec_domain import ExecProcessDomain
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL

proc, _domain = ExecProcessDomain.launch_posix(
    [
        sys.executable,
        "-I",
        str(Path(__file__).with_name("_host_death_child.py")),
        "leader",
        sys.argv[1],
    ],
    process_control=SYSTEM_PROCESS_CONTROL,
    stdin=subprocess.PIPE,
)
assert proc.stdin is not None
# The release byte: the Execution Host writes it once the host registered the child.
proc.stdin.write(b"\x01")
proc.stdin.flush()
sys.stdout.write(f"{proc.pid}\n")
sys.stdout.flush()
time.sleep(60)
