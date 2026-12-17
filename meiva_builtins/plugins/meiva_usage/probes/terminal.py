from __future__ import annotations

import errno
import os
import re
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from pty import openpty
from select import select
from shutil import which
from tempfile import TemporaryDirectory
from typing import Literal

from loguru import logger

from base.lm.harness.claude import OAUTH_TOKEN_ENV
from base.native_process.os_platform import LockTimeoutError, file_lock
from base.sessions.posixproc import wait_for_process_group_exit
from base.sessions.pty.screen import PtyScreen
from base.toolchain.progress_timeout import STOP_KILL_REAP_S
from meiva_builtins.plugins.meiva_usage.types import UsageProbeError

_COLUMNS = 132
_ROWS = 50
_SIGTERM_WAIT_S = 0.5
_STARTUP_SETTLE_S = 0.5
_USAGE_TIMEOUT_S = 35.0
_PROMPT = re.compile(r"^[ \t]*(?:>|\u276f)[^\S\n]*(.*)$", re.MULTILINE)
_SELECTED_TRUST = re.compile(r"^\s*(?:>|\u276f)\s+Yes, I trust this folder\s*$", re.MULTILINE)
_LOGIN_REQUIRED = re.compile(
    r"^\s*(?:Please (?:log|sign) in\b|Not logged in\b|Select (?:a |your )?(?:login|authentication) method\b)",
    re.MULTILINE | re.IGNORECASE,
)
_SESSION_ENV_KEYS = ("PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")


def _read(master: int, screen: PtyScreen, deadline: float) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not select([master], [], [], remaining)[0]:
        return False
    try:
        data = os.read(master, 65536)
    except OSError as exc:
        if exc.errno == errno.EIO:
            return False
        raise
    if not data:
        return False
    screen.feed(data)
    return True


def _wait_for[T](
    master: int, screen: PtyScreen, deadline: float, inspect: Callable[[str], T | None]
) -> T:
    while True:
        visible = screen.render(scrollback=False)
        if _LOGIN_REQUIRED.search(visible):
            raise UsageProbeError("Official CLI requires sign-in")
        result = inspect(visible)
        if result is not None:
            return result
        if not _read(master, screen, deadline):
            raise UsageProbeError("Official CLI usage panel timed out or closed")


def _startup_state(
    visible: str, directory: str
) -> Literal["ready", "trust", "select_trust"] | None:
    prompts = [match[1] for match in _PROMPT.finditer(visible)]
    has_cli_prompt = "Claude Code v" in visible or "? for shortcuts" in visible
    if (
        has_cli_prompt
        and prompts
        and prompts[-1].strip() not in ("Yes, I trust this folder", "No, exit")
    ):
        return "ready"
    if "Accessing workspace:" in visible and directory in visible:
        if _SELECTED_TRUST.search(visible):
            return "trust"
        if re.search(r"^\s*\u276f No, exit\s*$", visible, re.MULTILINE):
            return "select_trust"
    return None


def _drain_startup(master: int, screen: PtyScreen, deadline: float) -> None:
    setup_deadline = min(deadline, time.monotonic() + _STARTUP_SETTLE_S)
    while _read(master, screen, setup_deadline):
        pass


def _open_panel(master: int, screen: PtyScreen, deadline: float, directory: str) -> None:
    state = _wait_for(master, screen, deadline, lambda text: _startup_state(text, directory))
    if state == "select_trust":
        _drain_startup(master, screen, deadline)
        if _startup_state(screen.render(scrollback=False), directory) != "select_trust":
            raise UsageProbeError("Official CLI changed its workspace trust prompt")
        os.write(master, b"\x1b[B")
        _wait_for(master, screen, deadline, _SELECTED_TRUST.search)
        _drain_startup(master, screen, deadline)
    if state != "ready":
        if _startup_state(screen.render(scrollback=False), directory) != "trust":
            raise UsageProbeError("Official CLI changed its workspace trust prompt")
        os.write(master, b"\r")
        _wait_for(
            master,
            screen,
            deadline,
            lambda text: True if _startup_state(text, directory) == "ready" else None,
        )
    os.write(master, b"/usage")
    _wait_for(
        master,
        screen,
        deadline,
        lambda text: (
            True if any(entry[1].strip() == "/usage" for entry in _PROMPT.finditer(text)) else None
        ),
    )
    os.write(master, b"\r")


def _wait_while_draining(process: subprocess.Popen[bytes], master: int, deadline: float) -> None:
    while process.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select([master], [], [], remaining)[0]:
            break
        try:
            if not os.read(master, 65536):
                break
        except BlockingIOError:
            continue
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            break
    _ = process.wait(timeout=max(0.0, deadline - time.monotonic()))


def _stop_process_group(process: subprocess.Popen[bytes], master: int) -> None:
    os.set_blocking(master, False)
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        _wait_while_draining(process, master, time.monotonic() + _SIGTERM_WAIT_S)
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


def _reap_process_group(process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + STOP_KILL_REAP_S
    try:
        _ = process.wait(timeout=STOP_KILL_REAP_S)
    except subprocess.TimeoutExpired:
        logger.warning("Timed out reaping official CLI process {}", process.pid)
    if not wait_for_process_group_exit(process.pid, timeout=max(0.0, deadline - time.monotonic())):
        logger.warning("Official CLI process group {} did not exit", process.pid)


def _capture[T](
    argv: tuple[str, ...],
    directory: str,
    environ: Mapping[str, str],
    parse: Callable[[str], T | None],
    timeout_s: float,
) -> T:
    master, slave = openpty()
    process = None
    try:
        try:
            termios.tcsetwinsize(slave, (_ROWS, _COLUMNS))
            process = subprocess.Popen(  # noqa: S603
                (sys.executable, str(Path(__file__).with_name("tty_child.py")), *argv),
                cwd=directory,
                env=dict(environ),
                stdin=subprocess.DEVNULL,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
        finally:
            os.close(slave)
        screen = PtyScreen(cols=_COLUMNS, rows=_ROWS, scrollback=0, raw_cap=0)
        deadline = time.monotonic() + timeout_s
        _open_panel(master, screen, deadline, directory)
        result = _wait_for(master, screen, deadline, parse)
        with suppress(OSError):
            os.write(master, b"\x1b")
        return result
    finally:
        try:
            if process is not None:
                _stop_process_group(process, master)
        finally:
            os.close(master)
        if process is not None:
            _reap_process_group(process)


def capture_usage_panel[T](
    argv: tuple[str, ...],
    *,
    user_home: Path,
    environ: Mapping[str, str],
    parse: Callable[[str], T | None],
    timeout_s: float = _USAGE_TIMEOUT_S,
) -> T:
    name = Path(argv[0]).name
    binary = which(argv[0], path=environ.get("PATH", os.defpath))
    if binary is None:
        raise UsageProbeError(f"Official CLI executable not found: {name}")
    keys = (*_SESSION_ENV_KEYS, OAUTH_TOKEN_ENV) if name == "claude" else _SESSION_ENV_KEYS
    env = {key: environ[key] for key in keys if key in environ}
    env.update(HOME=str(user_home), TERM="screen-256color")
    lock = user_home / ".cache" / "meiva" / f"usage-{name}.lock"
    try:
        with (
            file_lock(lock, timeout_s=0),
            TemporaryDirectory(prefix=f"usage-{name}-", dir=lock.parent) as directory,
        ):
            return _capture((binary, *argv[1:]), directory, env, parse, timeout_s)
    except LockTimeoutError:
        raise UsageProbeError(f"Official CLI usage collection is already running: {name}") from None
