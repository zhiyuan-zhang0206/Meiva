"""Open the explicitly selected daemon socket and upgrade the verified connection."""

import asyncio
import socket
import stat as stat_mod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from websockets.asyncio.client import ClientConnection, unix_connect
from websockets.exceptions import WebSocketException

from base.lm.harness.codex.daemon_peer import DaemonPeer
from base.lm.harness.codex.daemon_transport import DaemonConnection


def discover_codex_daemon_socket(*, home_dir: Path, environ: Mapping[str, str]) -> Path:
    """Locate the local Codex Desktop app-server control Unix socket."""
    raw_codex_home = environ.get("CODEX_HOME", "").strip()
    codex_root = Path(raw_codex_home) if raw_codex_home else home_dir / ".codex"
    if not codex_root.is_absolute():
        codex_root = home_dir / codex_root
    candidate = codex_root / "app-server-control" / "app-server-control.sock"
    try:
        info = candidate.stat()
    except OSError as error:
        raise FileNotFoundError(
            f"Codex daemon control socket not found at {candidate}; "
            "start Codex Desktop/daemon or pass --daemon-socket"
        ) from error
    if not stat_mod.S_ISSOCK(info.st_mode):
        raise FileNotFoundError(
            f"Codex daemon control path is not a Unix socket: {candidate}; "
            "pass --daemon-socket to override"
        )
    return candidate


@dataclass(frozen=True, slots=True)
class _WebSocket:
    connection: ClientConnection

    async def recv(self) -> str | bytes:
        return await self.connection.recv()

    async def send(self, data: str) -> None:
        try:
            await self.connection.send(data)
        except WebSocketException as error:
            raise ConnectionError("Codex daemon socket closed while sending") from error

    async def close(self) -> None:
        await self.connection.close()


async def connect_codex_socket(
    path: Path,
    *,
    uid: int,
    peer: Callable[[socket.socket], DaemonPeer],
    make_socket: Callable[[], socket.socket],
) -> DaemonConnection:
    if not path.is_absolute():
        raise ValueError("The Codex daemon socket path must be absolute")
    sock = make_socket()
    try:
        sock.settimeout(0)
        async with asyncio.timeout(10):
            await asyncio.get_running_loop().sock_connect(sock, str(path))
            owner = peer(sock)
            if owner.uid != uid or owner.pid <= 0:
                raise PermissionError("Codex daemon socket peer does not match the current user")
            connection = await unix_connect(
                sock=sock, compression=None, max_size=16 * 1024 * 1024, close_timeout=2
            )
    except (OSError, ValueError, TimeoutError, WebSocketException) as error:
        sock.close()
        raise ConnectionError(f"Cannot connect to the selected Codex daemon: {error}") from error
    except asyncio.CancelledError:
        sock.close()
        raise
    return DaemonConnection(_WebSocket(connection), owner.pid)
