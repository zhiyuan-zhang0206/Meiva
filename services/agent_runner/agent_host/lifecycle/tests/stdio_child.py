"""Child process for `test_host_start.py`: rotate this process's stderr file, then write to it."""

import os
import sys

from services.agent_runner.agent_host.lifecycle.stdio import rotate_stderr_file

rotated = rotate_stderr_file(int(sys.argv[1]))
_ = os.write(2, b"stderr after rotation\n")
_ = os.write(1, b"stdout after rotation\n")
_ = os.write(2, f"rotated={rotated}\n".encode())
