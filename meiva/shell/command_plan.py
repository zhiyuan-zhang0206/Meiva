# meiva:note
# What a foreground command that may move to the background is made of, as functions of values: the
# script that keeps it, the files the keeper shares with whoever follows it, the label its
# background session gets and the text the caller reads when it moves. `foreground.py` runs these.
# meiva:link meiva/shell/docs/auto-background.md
from __future__ import annotations

import math
import re
import shlex
from pathlib import Path

from meiva.shell import session_plan

# meiva:note
# How long `run` waits for a command before it moves it to the background. Long enough for the
# ordinary build step or search to answer in the same call, short against the 300 s an execution
# may last, so several slow commands in one execution still fit.
DEFAULT_WAIT_S = 30.0

# meiva:note
# How long a new session may take to pick the command up. Its login shell reads the user's profile
# first, which takes seconds on a loaded machine; past this the session is broken, not slow.
ADOPT_TIMEOUT_S = 30.0
ADOPT_POLL_S = 0.05

SCRATCH_PREFIX = "meiva-shell-"
COMMAND_FILE = "command"
LIFELINE_FILE = "lifeline"
STDOUT_FILE = "stdout"
STDERR_FILE = "stderr"
CODE_FILE = "code"
ADOPTED_FILE = "adopted"

# meiva:note
# The part of the output repeated in the message: enough to recognise progress, bounded because the
# log holds everything.
_TAIL_LINES = 20
_TAIL_CHARS = 2000

_LABEL_WORDS = 3
_LABEL_CHARS = 40
_LEADING_CD = re.compile(r"\s*cd\s+[^;&|]+(?:&&|;)\s*")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PLAIN_WORD = re.compile(r"[A-Za-z0-9./][A-Za-z0-9._/+-]*")


def validate_wait(wait: float) -> float:
    if not math.isfinite(wait) or wait <= 0:
        raise ValueError(f"wait must be a positive finite number of seconds, got {wait!r}")
    return wait


# meiva:note
# The keeper leads the command's process group and gets the lifeline as its stdin. Its first child
# blocks on it: the lifeline is a FIFO that every process responsible for the command holds open for writing; when the last of them closes it
# or dies, the read ends and that child stops the group and removes the directory. It ignores the
# TERM it sends so that it lives to send the KILL. The command comes from a file: in the keeper's
# argv it would match the command's own `pkill -f`. The keeper's stderr is not the command's, so
# the shell's "Killed: 9" reports stay out of it. The code file appears whole, by rename.
def keeper_script(grace_s: float) -> str:
    return f"""exec 3<&0 </dev/null 4>&2 2>/dev/null
(
  trap '' HUP INT TERM
  read -r _ <&3
  kill -TERM 0
  sleep {grace_s:g}
  rm -rf -- "$1"
  kill -KILL 0
) >/dev/null 4>&- &
/bin/sh -c "$(cat "$1/{COMMAND_FILE}")" 2>&4 3<&- 4>&-
code=$?
echo "$code" >"$1/{CODE_FILE}.part" && mv "$1/{CODE_FILE}.part" "$1/{CODE_FILE}"
exit "$code"
"""


def keeper_argv(directory: Path, grace_s: float) -> list[str]:
    return ["/bin/sh", "-c", keeper_script(grace_s), "meiva-shell", str(directory)]


# meiva:note
# The line a background session runs to take the command over. The follower is stdlib only, so it
# starts isolated and without site packages.
def follow_line(python_executable: str, follower: Path, directory: Path, pid: int) -> str:
    return shlex.join([python_executable, "-I", "-S", str(follower), str(directory), str(pid)])


# meiva:note
# A session name from the command's first plain words (`uv run pytest tests -q` gives
# `uv-run-pytest`). It is shown in lists and messages, so an assignment, which may carry a secret,
# never enters it.
def command_label(cmd: str) -> str:
    words: list[str] = []
    for word in _LEADING_CD.sub("", cmd, count=1).split():
        if not words and _ASSIGNMENT.match(word):
            continue
        if len(words) == _LABEL_WORDS or not _PLAIN_WORD.fullmatch(word):
            break
        words.append(word.rsplit("/", 1)[-1])
    slug = re.sub(r"[^a-z0-9]+", "-", " ".join(words).lower())
    slug = slug.lstrip("-0123456789")[:_LABEL_CHARS].strip("-")
    label = slug or "command"
    session_plan.validate_name(label)
    return label


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-_TAIL_LINES:])[-_TAIL_CHARS:]


def moved_message(
    *, session_id: int, pid: int, output_path: str, stdout: str, stderr: str, elapsed_s: float
) -> str:
    lines = [
        f"The command was still running after {elapsed_s:.0f} s, so it moved to background shell "
        f"{session_id} (PID {pid}). It is the same process: it was not stopped or restarted.",
        "Statements after this call did not run.",
        f"Log, with all output so far and to come: {output_path}",
        "Wait: you get a message with the exit code when it finishes, so do not run it again.",
        f"Check: meiva.shell.sessions.capture({session_id}), or read the log.",
        f"Stop: meiva.shell.sessions.kill({session_id}).",
    ]
    for name, text in (("stdout", stdout), ("stderr", stderr)):
        tail = _tail(text)
        lines.append(f"Last {name} so far:\n{tail}" if tail else f"No {name} so far.")
    return "\n".join(lines)
