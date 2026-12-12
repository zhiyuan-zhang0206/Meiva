from __future__ import annotations

import fcntl
import os
import signal
import sys
import tty
from pathlib import Path


def _expect(fd: int, expected: bytes) -> None:
    received = bytearray()
    while len(received) < len(expected):
        received.extend(os.read(fd, len(expected) - len(received)))
    assert received == expected


def _show(fd: int, text: str) -> None:
    _ = os.write(fd, b"\x1b[2J\x1b[H" + text.replace("\n", "\r\n").encode())


def _interactive(exit_marker: Path | None, *, oauth: bool = False) -> None:
    if oauth and not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        print("Please sign in to continue", flush=True)
        return
    assert ("CLAUDE_CODE_OAUTH_TOKEN" in os.environ) == oauth
    assert "ANTHROPIC_API_KEY" not in os.environ
    fd = os.open("/dev/tty", os.O_RDWR)
    tty.setraw(fd)
    if exit_marker is not None:

        def restore_terminal(_signal: int, _frame: object) -> None:
            _show(fd, "restoring terminal")
            _ = exit_marker.write_text(str(os.getpid()))
            raise SystemExit(0)

        _ = signal.signal(signal.SIGTERM, restore_terminal)
    else:
        scope = f"Accessing workspace:\n{Path.cwd()}\n"
        _show(fd, scope + "\u276f No, exit\n   Yes, I trust this folder\n")
        _expect(fd, b"\x1b[B")
        _show(fd, scope + "   No, exit\n\u276f Yes, I trust this folder\n")
        _expect(fd, b"\r")
    _show(fd, "Claude Code vtest\n\u276f\n")
    _expect(fd, b"/usage")
    _show(fd, "Claude Code vtest\n\u276f /usage\n")
    _expect(fd, b"\r")
    if oauth:
        _show(
            fd,
            "Settings  Status  Config  Usage  Stats\n"
            "Current week (all models)\n"
            "####|#   95% used\nResets Dec 14 at 10pm (Asia/Shanghai) · day 5 of 7\n",
        )
    else:
        _show(fd, "fixture quota panel ready\n")
    _expect(fd, b"\x1b")
    if exit_marker is not None:
        signal.pause()


def main(argv: list[str]) -> None:
    if argv[0] == "claude-oauth":
        _interactive(None, oauth=True)
        return
    if argv[0] == "interactive":
        _interactive(Path(argv[1]) if len(argv) > 1 else None)
        return
    if argv[0] == "signed-out":
        print("Please sign in to continue", flush=True)
        return
    if argv[0] not in {"hang", "orphan"}:
        raise AssertionError("unexpected child process")
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    fd = os.open(argv[1], os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    if os.fork() and argv[0] == "orphan":
        return
    signal.pause()


if __name__ == "__main__":
    main(sys.argv[1:])
