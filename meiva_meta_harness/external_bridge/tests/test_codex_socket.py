from __future__ import annotations

import socket
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from base.lm.harness.codex.daemon_peer import DaemonPeer
from meiva_meta_harness.external_bridge.core.codex_socket import (
    connect_codex_socket,
    discover_codex_daemon_socket,
)


def _bind_unix_socket(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(1)
    return sock


def test_discover_codex_daemon_socket_resolves_symlink_and_codex_home(tmp_path: Path) -> None:
    with TemporaryDirectory(prefix="cdx-") as short_dir:
        real_sock = Path(short_dir) / "daemon.sock"
        server = _bind_unix_socket(real_sock)
        try:
            default_link = tmp_path / ".codex" / "app-server-control" / "app-server-control.sock"
            default_link.parent.mkdir(parents=True)
            default_link.symlink_to(real_sock)
            assert discover_codex_daemon_socket(home_dir=tmp_path, environ={}) == default_link

            custom_root = tmp_path / "alt-codex"
            custom_link = custom_root / "app-server-control" / "app-server-control.sock"
            custom_link.parent.mkdir(parents=True)
            custom_link.symlink_to(real_sock)
            assert (
                discover_codex_daemon_socket(
                    home_dir=tmp_path, environ={"CODEX_HOME": str(custom_root)}
                )
                == custom_link
            )
            assert (
                discover_codex_daemon_socket(home_dir=tmp_path, environ={"CODEX_HOME": "alt-codex"})
                == custom_link
            )
        finally:
            server.close()


def test_discover_codex_daemon_socket_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="not found"):
        _ = discover_codex_daemon_socket(home_dir=tmp_path, environ={})

    plain = tmp_path / ".codex" / "app-server-control" / "app-server-control.sock"
    plain.parent.mkdir(parents=True)
    _ = plain.write_text("not a socket")
    with pytest.raises(FileNotFoundError, match="not a Unix socket"):
        _ = discover_codex_daemon_socket(home_dir=tmp_path, environ={})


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
