import os
import socket
import stat
from pathlib import Path

from base import paths


def test_long_node_home_mcp_sockets_use_deterministic_short_fallback(tmp_path: Path) -> None:
    cutover_home = Path(
        "/Users/Shared/.meiva-cutover-example-501/volume/metaharness-history-readonly-294c/node-home"
    )
    assert len(str(cutover_home)) > 90

    comp_sock = paths.computer_mcp_socket(cutover_home)
    chrome_sock = paths.chrome_mcp_socket(cutover_home, 9222)
    chrome_alt = paths.chrome_mcp_socket(cutover_home, 9333)
    daemon_sock = Path(paths.mcp_daemon_shared_socket(cutover_home))

    fallback = paths.mcp_socket_fallback_dir()
    assert fallback == Path("/tmp") / f"meiva-mcp-{os.getuid()}"  # noqa: S108
    for sock in (comp_sock, chrome_sock, chrome_alt, daemon_sock):
        assert sock.parent == fallback
        assert sock.suffix == ".sock"
        assert len(str(sock).encode("utf-8")) <= paths.MCP_SUN_PATH_MAX

    unnormalized = cutover_home / "sub" / ".."
    assert paths.computer_mcp_socket(unnormalized) == comp_sock
    assert paths.chrome_mcp_socket(unnormalized, 9222) == chrome_sock
    assert Path(paths.mcp_daemon_shared_socket(unnormalized)) == daemon_sock

    other_home = tmp_path / ("long-node-home-" + "x" * 90)
    assert paths.computer_mcp_socket(other_home) != comp_sock
    assert chrome_sock != chrome_alt


def test_long_node_home_mcp_socket_parent_permissions_and_bind(tmp_path: Path) -> None:
    long_home = tmp_path / ("cutover-volume-" + "a" * 80) / "node-home"
    comp_sock = paths.computer_mcp_socket(long_home)
    chrome_sock = paths.chrome_mcp_socket(long_home, 9222)
    assert comp_sock.parent == paths.mcp_socket_fallback_dir()

    parent = paths.ensure_mcp_socket_parent(comp_sock)
    assert parent == paths.mcp_socket_fallback_dir()
    assert stat.S_IMODE(parent.lstat().st_mode) == 0o700

    with (
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s_comp,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s_chrome,
    ):
        try:
            s_comp.bind(str(comp_sock))
            s_comp.listen(1)
            s_chrome.bind(str(chrome_sock))
            s_chrome.listen(1)
            assert chrome_sock in paths.chrome_mcp_socket_candidates(long_home)
        finally:
            comp_sock.unlink(missing_ok=True)
            chrome_sock.unlink(missing_ok=True)
