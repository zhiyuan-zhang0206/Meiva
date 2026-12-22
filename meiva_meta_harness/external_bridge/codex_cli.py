"""Serve one claimed Codex thread through the desktop app's own daemon socket."""

import asyncio
import socket
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from base.lm.harness.codex.daemon_peer import daemon_peer
from base.lm.harness.codex.daemon_transport import DaemonAppServer, DaemonConnection
from base.lm.harness.codex.desktop import DesktopSession

from .core.attached_sender import sender_lock
from .core.bridge_client import BridgeClient
from .core.codex_sender import CodexSender
from .core.codex_socket import connect_codex_socket
from .core.codex_state import open_codex_state


@dataclass(frozen=True, slots=True)
class CodexEndpoint:
    uid: int
    darwin: bool
    discover: Callable[[], Path]
    clock: Callable[[], float]

    def resolve_path(self) -> Path:
        resolved = self.discover()
        if not resolved.is_absolute():
            raise ValueError("The Codex daemon socket path must be absolute")
        return resolved


async def _connect(endpoint: CodexEndpoint) -> DaemonConnection:
    try:
        path = endpoint.resolve_path()
    except FileNotFoundError as error:
        raise ConnectionError(str(error)) from error
    return await connect_codex_socket(
        path,
        uid=endpoint.uid,
        peer=daemon_peer,
        make_socket=partial(socket.socket, socket.AF_UNIX, socket.SOCK_STREAM),
    )


async def run_codex(bridge: BridgeClient, endpoint: CodexEndpoint, state_dir: Path) -> None:
    def session(wake: asyncio.Event) -> DesktopSession:
        return DesktopSession(
            bridge.binding.native_session_id,
            DaemonAppServer(partial(_connect, endpoint)),
            wake,
        )

    binding = bridge.binding
    path = state_dir / f"codex-{binding.binding_id}.{binding.generation}.db"
    with sender_lock(path.with_suffix(".lock")):
        state = open_codex_state(path, binding, darwin=endpoint.darwin)
        await CodexSender(bridge, state, session, clock=endpoint.clock).run()
