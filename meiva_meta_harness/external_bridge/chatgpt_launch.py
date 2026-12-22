"""How the ChatGPT app is told to start `chatgpt_codex` in place of its own Codex executable."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Final

from base.host.system.launchd import render_unit_plist

CODEX_PATH_VARIABLE: Final[str] = "CODEX_CLI_PATH"
CHATGPT_LABEL: Final[str] = "meiva.chatgpt"
_PROGRAM = "meiva_meta_harness/external_bridge/chatgpt_codex.py"
_RESOURCES = "/Applications/ChatGPT.app/Contents/Resources"
_CODEX = f"{_RESOURCES}/codex-cli/CodexCLI.app/Contents/MacOS/codex"


def render_codex_command(*, venv: Path, sockets_dir: Path) -> str:
    """The executable the app is pointed at.

    The app cannot start without a Codex, so this one runs the app's own when the Meiva release in
    `venv` has no `chatgpt_codex`, and searches the app for it when an update has moved it.
    """
    release = shlex.quote(str(venv))
    sockets = shlex.quote(str(sockets_dir))
    return f"""\
#!/bin/sh
# Written by `meiva bridge chatgpt`.
codex={_CODEX}
[ -x "$codex" ] ||
  codex=$(/usr/bin/find {_RESOURCES} -name codex -type f -perm -u+x | /usr/bin/head -n 1)
for program in {release}/lib/python3*/site-packages/{_PROGRAM}; do
  [ -f "$program" ] && exec {release}/bin/python -I -B "$program" {sockets} "$codex" "$@"
done
exec "$codex" "$@"
"""


def render_chatgpt_plist(*, command: Path, logs_dir: Path) -> bytes:
    """A LaunchAgent that names `command` to every app the user opens after logging in."""
    return render_unit_plist(
        label=CHATGPT_LABEL,
        program_arguments=("/bin/launchctl", "setenv", CODEX_PATH_VARIABLE, str(command)),
        working_directory=logs_dir,
        stdout_path=logs_dir / f"{CHATGPT_LABEL}.stdout.log",
        stderr_path=logs_dir / f"{CHATGPT_LABEL}.stderr.log",
        environment={},
        lifecycle={"LimitLoadToSessionType": "Aqua", "RunAtLoad": True},
    )
