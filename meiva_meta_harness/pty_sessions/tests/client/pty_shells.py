from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import psutil

from meiva.support.sessions.pty import client
from meiva.support.sessions.pty.client import PtyClientConfig
from meiva.support.sessions.pty.keys import keys_to_bytes
from meiva_meta_harness.pty_sessions.tests.pty_service import service_socket

WAIT_S = 30.0


def wait_for(
    predicate: Callable[[], bool], timeout: float = WAIT_S, interval: float = 0.05
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def new(
    home: Path,
    name: str,
    cwd: Path,
    env: dict[str, str] | None = None,
    cmd: str | None = None,
    *,
    config: PtyClientConfig | None = None,
) -> bool:
    return client.create_session(
        name,
        str(cwd),
        env or {},
        cmd,
        config=config or PtyClientConfig(socket_path=service_socket(home)),
    )


def type_line(home: Path, name: str, text: str) -> None:
    client.send(name, text.encode() + b"\r", socket_path=service_socket(home))


def press(home: Path, name: str, *keys: str) -> None:
    client.send(name, keys_to_bytes(keys), socket_path=service_socket(home))


def screen(home: Path, name: str, *, scrollback: bool = True) -> str:
    return client.capture(name, 200, scrollback=scrollback, socket_path=service_socket(home))


def output_until(home: Path, name: str, word: str, *, timeout: float = WAIT_S) -> str:

    def seen() -> bool:
        return word in [line.strip() for line in screen(home, name).split("\n")]

    assert wait_for(seen, timeout), f"output line {word!r} never appeared:\n{screen(home, name)}"
    return screen(home, name)


def shell_process(home: Path, name: str) -> psutil.Process:
    (info,) = [s for s in client.list_sessions(socket_path=service_socket(home)) if s.name == name]
    return psutil.Process(info.pid)


def gone(process: psutil.Process) -> bool:
    try:
        return process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
