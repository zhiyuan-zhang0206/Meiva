# meiva:note
# `Host`: the port to this machine's processes, executables and platform.
#
# A component that starts a process, looks up an executable or branches on the platform takes a
# `host: Host` as a required argument and calls `host.run`, `host.which`, `host.platform`,
# `host.uid` and `host.environ` instead of `subprocess`, `shutil.which`, `sys.platform`,
# `os.getuid` and `os.environ`. The composition root builds one with
# `Host.system(environ=...)`; a test builds the host it wants, with
# `FakeCommands` (`meiva_meta_harness/host/system/tests/fake_commands.py`) as `run` and plain values for the rest.
# A test that really needs a process uses `Host.system(environ={})` and patches nothing.
# Pure definitions take the planned command, paths and policy values instead of `Host`;
# the registration shell captures those inputs at its existing effect boundary.
#
# `run` uses the TOOL recipe and its lifecycle: its timeout bounds the whole process
# tree. The five fields are the whole port; another capability gets its own port or a reviewed
# addition here, so the object does not become a bag of everything the machine can do. `environ`
# is the process environment as a read-only snapshot. The system port derives the default child
# environment from that snapshot. Callers can pass a prepared environment through `env=`.

from __future__ import annotations

import os
import pwd
import shutil
import socket
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Unpack, overload

from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import ProcessKind
from base.host.proc import CommandRunner, PopenOptions
from base.native_process.os_platform import Platform

__all__ = [
    "Host",
    "local_hostname",
    "process_account",
]


# meiva:note
# The kernel hostname of this machine.
def local_hostname() -> str:
    return socket.gethostname()


# meiva:note
# The running process's real uid, account name and home directory from the OS account database.
def process_account() -> tuple[int, str, Path]:
    uid = os.getuid()
    entry = pwd.getpwuid(uid)
    return uid, entry.pw_name, Path(entry.pw_dir)


@dataclass(frozen=True, slots=True)
class _ToolRunner:
    environment: Mapping[str, str]

    @overload
    def __call__(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        capture_output: bool = False,
        input: bytes | str | None = None,
        text: Literal[True],
        **options: Unpack[PopenOptions],
    ) -> subprocess.CompletedProcess[str]: ...

    @overload
    def __call__(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        capture_output: bool = False,
        input: bytes | str | None = None,
        text: Literal[False] | None = None,
        **options: Unpack[PopenOptions],
    ) -> subprocess.CompletedProcess[bytes]: ...

    def __call__(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        capture_output: bool = False,
        input: bytes | str | None = None,
        text: bool | None = None,
        **options: Unpack[PopenOptions],
    ) -> subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]:
        options.setdefault("env", self.environment)
        if text:
            return run_bounded(
                ProcessKind.TOOL,
                argv,
                timeout,
                capture_output=capture_output,
                input=input,
                text=True,
                **options,
            )
        return run_bounded(
            ProcessKind.TOOL,
            argv,
            timeout,
            capture_output=capture_output,
            input=input,
            **options,
        )


@dataclass(frozen=True)
class Host:
    """This machine as a component sees it: run a command, find a program, platform, user."""

    run: CommandRunner
    # `shutil.which` in production: a program name or path to its resolved path, or None.
    which: Callable[[str], str | None]
    platform: Platform
    # The real user id of the process (`os.getuid()`).
    uid: int
    # meiva:note
    # The environment variables of the process: the mapping the root hands in, held read-only.
    environ: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "environ", MappingProxyType(dict(self.environ)))

    @classmethod
    def system(cls, *, environ: Mapping[str, str]) -> Host:
        # meiva:note
        # The real machine; the composition root's constructor. The root names the environment it
        # holds (its configuration owner's `process_environment()`), so this constructor reads none.
        #
        # The platform and the user id are the two facts it does read, and they stay here: this is
        # the door that builds the port, and `meizel.toml` records its two acquisitions. Handing
        # them in would make each of the nineteen call sites read `Platform.current()` and
        # `os.getuid()` itself — the same two system calls, booked once per caller.
        return cls(
            run=_ToolRunner(child_environment(ProcessKind.TOOL, environ=environ)),
            which=shutil.which,
            platform=Platform.current(),
            uid=os.getuid(),
            environ=environ,
        )
