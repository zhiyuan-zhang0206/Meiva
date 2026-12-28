"""Render and write LaunchAgent definitions."""

from __future__ import annotations

import plistlib
from collections.abc import Mapping, Sequence
from itertools import takewhile
from pathlib import Path

from base.host.atomic_io import write_bytes_atomic, write_text_atomic

# User-owned LaunchAgents default to a mode the permissions helper can safely retire.
LAUNCHD_PLIST_MODE = 0o644
_HELPER_EXECUTABLE = "MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper"


def launcher_prefix_length(argv: Sequence[str]) -> int:
    """The length of the optional permissions helper launcher prefix."""
    if len(argv) >= 3 and tuple(argv[1:3]) == ("--run", "--"):
        executable = argv[0]
        if executable == _HELPER_EXECUTABLE or executable.endswith("/" + _HELPER_EXECUTABLE):
            return 3
    return 0


def launchd_program_arguments(print_output: str) -> tuple[str, ...]:
    """The argument block of a loaded job reported by launchctl print."""
    lines = iter(print_output.splitlines())
    for line in lines:
        if line.strip() == "arguments = {":
            return tuple(takewhile(lambda arg: arg != "}", map(str.strip, lines)))
    return ()


def write_launchd_plist(path: Path, body: bytes | str, *, mode: int = LAUNCHD_PLIST_MODE) -> None:
    """Atomically install a LaunchAgent with explicit permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        write_bytes_atomic(path, body, mode=mode & 0o777)
    else:
        write_text_atomic(path, body, encoding="utf-8", mode=mode & 0o777)


def render_unit_plist(
    *,
    label: str,
    program_arguments: Sequence[str],
    working_directory: Path,
    stdout_path: Path,
    stderr_path: Path,
    environment: Mapping[str, str],
    lifecycle: Mapping[str, object],
) -> bytes:
    """The one LaunchAgent plist renderer: every Meiva unit is this shape.

    Keys come in the order `Label`, `ProgramArguments`, the `lifecycle` keys, `WorkingDirectory`,
    `StandardOutPath`, `StandardErrorPath`, `EnvironmentVariables`.
    """
    return plistlib.dumps(
        {
            "Label": label,
            "ProgramArguments": list(program_arguments),
            **lifecycle,
            "WorkingDirectory": str(working_directory),
            "StandardOutPath": str(stdout_path),
            "StandardErrorPath": str(stderr_path),
            "EnvironmentVariables": dict(environment),
        },
        fmt=plistlib.FMT_XML,
        sort_keys=False,
    )
