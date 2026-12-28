"""Render and write LaunchAgent definitions."""

from __future__ import annotations

import plistlib
from collections.abc import Mapping, Sequence
from itertools import takewhile
from pathlib import Path

from base.host.atomic_io import write_bytes_atomic, write_text_atomic
from base.paths import PERMISSIONS_HELPER_APP_NAME, PERMISSIONS_HELPER_BUNDLE_EXECUTABLE

# User-owned LaunchAgents default to a mode the permissions helper can safely retire.
LAUNCHD_PLIST_MODE = 0o644
_HELPER_EXECUTABLE = f"{PERMISSIONS_HELPER_APP_NAME}/{PERMISSIONS_HELPER_BUNDLE_EXECUTABLE}"
_RUN_ARGUMENTS = ("--run", "--")


def launcher_prefix_length(argv: Sequence[str]) -> int:
    """The length of the optional permissions helper launcher prefix."""
    if len(argv) >= 3 and tuple(argv[1:3]) == _RUN_ARGUMENTS:
        executable = argv[0]
        if executable == _HELPER_EXECUTABLE or executable.endswith("/" + _HELPER_EXECUTABLE):
            return 3
    return 0


def permissions_launch_arguments(argv: Sequence[str], *, launcher: Path | None) -> Sequence[str]:
    """Attribute a LaunchAgent command to the signed helper when one is selected."""
    return argv if launcher is None else (str(launcher), *_RUN_ARGUMENTS, *argv)


def launchd_program_arguments(print_output: str) -> tuple[str, ...]:
    """Arguments whose first entry names the loaded job's executable."""
    fields = tuple(map(str.strip, print_output.splitlines()))
    program = next(
        (line.removeprefix("program = ") for line in fields if line.startswith("program = ")), None
    )
    lines = iter(fields)
    for line in lines:
        if line == "arguments = {":
            args = tuple(takewhile(lambda arg: arg != "}", lines))
            return args if program is None or args[:1] == (program,) else ()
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
