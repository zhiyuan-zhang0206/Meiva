# meiva:note
# The log-flush constants the line a background session executes is built from, and the launch file that carries that line, as functions of values. `background.py` reads the process and the disk and runs what these describe.
# meiva:link meiva/shell/docs/shell.md
from __future__ import annotations

import shlex
from pathlib import Path

# meiva:note
# How long a run waits for its log to catch up before exiting, and how often it looks. The shell exits the moment the command does, and the session close then kills the process group; a `tee` still draining the pipe dies with the command's last lines in it, leaving a log that exists (`allocate_output_path` touches it) and stays empty. The wait is bounded so a grandchild that inherited stdout cannot postpone the completion, and it costs one `tail` in the normal case.
LOG_FLUSH_WAIT_S = 1.0
LOG_FLUSH_POLL_S = 0.05

# meiva:note
# Bytes read from the end of the log when looking for the run's exit marker, enough to cover the marker plus a command line written without a trailing newline.
EXIT_TAIL_BYTES = 128


# meiva:note
# The launch file removes itself, then runs the line; the session sources it, so a long line stays out of a canonical-mode PTY input buffer.
def launch_file_text(line: str, path: Path) -> str:
    return f"command rm -f -- {shlex.quote(str(path))}\n{line}\n"


def source_command(path: Path) -> str:
    return f". {shlex.quote(str(path))}"
