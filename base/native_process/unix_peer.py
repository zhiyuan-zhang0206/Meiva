"""Kernel-reported identity of a local Unix socket peer."""

from __future__ import annotations

import socket
import struct
from typing import Protocol, runtime_checkable

from base.native_process.os_platform import is_linux, is_macos


class UnixPeerError(RuntimeError):
    """The kernel could not report the local Unix socket peer."""


@runtime_checkable
class UnixPeerSocket(Protocol):
    def getsockopt(self, level: int, option: int, buflen: int = 0, /) -> int | bytes: ...


def peer_pid(sock: socket.socket | UnixPeerSocket) -> int:
    """Kernel-reported peer; a JSON PID cannot authenticate a local socket."""
    if is_macos():
        peer = sock.getsockopt(0, 2)  # SOL_LOCAL / LOCAL_PEERPID
        if isinstance(peer, int):
            return peer
    if is_linux():
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if isinstance(credentials, bytes):
            return struct.unpack("3i", credentials)[0]
    raise UnixPeerError("native Unix peer identity is unavailable on this platform")
