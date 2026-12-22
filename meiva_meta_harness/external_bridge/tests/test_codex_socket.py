from __future__ import annotations

import socket
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from base.lm.harness.codex.daemon_peer import DaemonPeer
from meiva_meta_harness.external_bridge.core.codex_socket import (
    CodexServer,
    chatgpt_sockets_dir,
    codex_servers,
    connect_codex_socket,
)


def _bind_unix_socket(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(1)
    return sock


def test_chatgpt_sockets_come_before_the_daemon_of_the_selected_codex_home(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    daemon = Path("app-server-control") / "app-server-control.sock"
    for environ, codex_home in (
        ({}, tmp_path / ".codex"),
        ({"CODEX_HOME": " "}, tmp_path / ".codex"),
        ({"CODEX_HOME": "alt-codex"}, tmp_path / "alt-codex"),
        ({"CODEX_HOME": str(tmp_path / "custom")}, tmp_path / "custom"),
    ):
        found = codex_servers(state_dir, home_dir=tmp_path, environ=environ)
        assert found == (CodexServer(codex_home / daemon, True),)

    app = chatgpt_sockets_dir(state_dir) / "4242.sock"
    app.parent.mkdir(parents=True)
    app.touch()
    assert codex_servers(state_dir, home_dir=tmp_path, environ={}) == (
        CodexServer(app, False),
        CodexServer(tmp_path / ".codex" / daemon, True),
    )


async def test_connect_codex_socket_rejects_relative_and_mismatched_uid() -> None:
    with pytest.raises(ValueError, match="must be absolute"):
        _ = await connect_codex_socket(
            Path("relative.sock"),
            uid=501,
            peer=lambda _sock: DaemonPeer(uid=501, pid=100),
            make_socket=lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM),
        )

    with TemporaryDirectory(prefix="cdx-") as short_dir:
        real_sock = Path(short_dir) / "daemon.sock"
        server = _bind_unix_socket(real_sock)
        try:
            with pytest.raises(ConnectionError, match="peer does not match"):
                _ = await connect_codex_socket(
                    real_sock,
                    uid=501,
                    peer=lambda _sock: DaemonPeer(uid=999, pid=100),
                    make_socket=lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM),
                )
        finally:
            server.close()
