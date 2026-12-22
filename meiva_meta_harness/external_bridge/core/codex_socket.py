"""Find this machine's Codex App Servers and open a verified connection to one."""

import asyncio
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from websockets.asyncio.client import ClientConnection, unix_connect
from websockets.exceptions import WebSocketException

from base.lm.harness.codex.daemon_peer import DaemonPeer
from base.lm.harness.codex.daemon_transport import DaemonConnection


def chatgpt_sockets_dir(state_dir: Path) -> Path:
    """Where each running ChatGPT app that `meiva bridge chatgpt` connected keeps its socket."""
    return state_dir / "chatgpt"


@dataclass(frozen=True, slots=True)
class CodexServer:
    """Where one App Server listens, and whether it is the one that Codex CLI sessions share."""

    path: Path
    serves_cli: bool


def codex_home_dir(home_dir: Path, environ: Mapping[str, str]) -> Path:
    raw = environ.get("CODEX_HOME", "").strip()
    # Joining keeps an absolute path as it is.
    return home_dir / (raw or ".codex")


def codex_servers(
    state_dir: Path, *, home_dir: Path, environ: Mapping[str, str]
) -> tuple[CodexServer, ...]:
    """This machine's App Servers: those of connected ChatGPT apps, then the Codex CLI's daemon."""
    daemon = codex_home_dir(home_dir, environ) / "app-server-control" / "app-server-control.sock"
    apps = sorted(chatgpt_sockets_dir(state_dir).glob("*.sock"))
    return (
        *(CodexServer(path, serves_cli=False) for path in apps),
        CodexServer(daemon, serves_cli=True),
    )


@dataclass(frozen=True, slots=True)
class _WebSocket:
    connection: ClientConnection

    async def recv(self) -> str | bytes:
        return await self.connection.recv()

    async def send(self, data: str) -> None:
        try:
            await self.connection.send(data)
        except WebSocketException as error:
            raise ConnectionError("Codex App Server socket closed while sending") from error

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
        raise ValueError("The Codex App Server socket path must be absolute")
    sock = make_socket()
    try:
        sock.settimeout(0)
        async with asyncio.timeout(10):
            await asyncio.get_running_loop().sock_connect(sock, str(path))
            owner = peer(sock)
            if owner.uid != uid or owner.pid <= 0:
                raise PermissionError(
                    "Codex App Server socket peer does not match the current user"
                )
            connection = await unix_connect(
                sock=sock, compression=None, max_size=16 * 1024 * 1024, close_timeout=2
            )
    except (OSError, ValueError, TimeoutError, WebSocketException) as error:
        sock.close()
        raise ConnectionError(f"No Codex App Server answers on {path}: {error}") from error
    except asyncio.CancelledError:
        sock.close()
        raise
    return DaemonConnection(_WebSocket(connection), owner.pid)
