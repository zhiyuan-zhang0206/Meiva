"""Wire a standalone Codex Desktop sender to its explicitly selected endpoints."""

import asyncio
import socket
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from base.lm.harness.codex.daemon_peer import daemon_peer
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession

from .core.attached_sender import sender_lock
from .core.bridge_client import BridgeClient
from .core.codex_sender import CodexSender
from .core.codex_socket import connect_codex_socket
from .core.codex_state import open_codex_state


@dataclass(frozen=True, slots=True)
class CodexEndpoint:
    path: Path
    uid: int
    darwin: bool

    def __post_init__(self) -> None:
        if not self.path.is_absolute():
            raise ValueError("The Codex daemon socket path must be absolute")


async def run_codex(bridge: BridgeClient, endpoint: CodexEndpoint, state_dir: Path) -> None:
    def session(wake: asyncio.Event) -> DesktopSession:
        connect = partial(
            connect_codex_socket,
            endpoint.path,
            uid=endpoint.uid,
            peer=daemon_peer,
            make_socket=partial(socket.socket, socket.AF_UNIX, socket.SOCK_STREAM),
        )
        return DesktopSession(bridge.binding.native_session_id, DaemonAppServer(connect), wake)

    binding = bridge.binding
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state_dir / f"codex-{binding.binding_id}.{binding.generation}.db"
    with sender_lock(path.with_suffix(".lock")):
        state = open_codex_state(path, binding, darwin=endpoint.darwin)
        await CodexSender(bridge, state, session).run()
