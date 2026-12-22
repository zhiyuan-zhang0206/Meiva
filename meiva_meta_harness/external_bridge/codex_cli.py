"""Serve one claimed Codex thread on the App Server of this machine that has it open."""

import asyncio
import socket
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from base.lm.harness.codex.daemon_peer import daemon_peer
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession

from .core.attached_sender import sender_lock
from .core.bridge_client import BridgeClient
from .core.codex_sender import CodexSender
from .core.codex_socket import CodexServer, connect_codex_socket
from .core.codex_state import open_codex_state


@dataclass(frozen=True, slots=True)
class CodexEndpoint:
    uid: int
    darwin: bool
    servers: Callable[[], tuple[CodexServer, ...]]
    clock: Callable[[], float]


async def run_codex(bridge: BridgeClient, endpoint: CodexEndpoint, state_dir: Path) -> None:
    def session(path: Path, wake: asyncio.Event) -> DesktopSession:
        connect = partial(
            connect_codex_socket,
            path,
            uid=endpoint.uid,
            peer=daemon_peer,
            make_socket=partial(socket.socket, socket.AF_UNIX, socket.SOCK_STREAM),
        )
        return DesktopSession(bridge.binding.native_session_id, DaemonAppServer(connect), wake)

    binding = bridge.binding
    path = state_dir / f"codex-{binding.binding_id}.{binding.generation}.db"
    with sender_lock(path.with_suffix(".lock")):
        state = open_codex_state(path, binding, darwin=endpoint.darwin)
        await CodexSender(bridge, state, endpoint.servers, session, clock=endpoint.clock).run()
