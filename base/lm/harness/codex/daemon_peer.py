"""Read the kernel credentials of a connected local Unix socket."""

import socket
from dataclasses import dataclass
from struct import unpack_from


@dataclass(frozen=True, slots=True)
class DaemonPeer:
    uid: int
    pid: int


def daemon_peer(sock: socket.socket) -> DaemonPeer:
    if hasattr(socket, "SO_PEERCRED"):
        pid, uid, _ = unpack_from(
            "=iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        return DaemonPeer(uid=uid, pid=pid)
    if not hasattr(socket, "LOCAL_PEERCRED"):
        raise OSError("Unix peer credentials are unavailable")

    # Darwin xucred starts with the version and effective UID. LOCAL_PEERPID
    # identifies the process at the other end of this same socket.
    sol_local, local_peerpid = 0, 2
    cred = sock.getsockopt(sol_local, socket.LOCAL_PEERCRED, 128)
    version, uid = unpack_from("=II", cred)
    if version != 0:
        raise ValueError("Unsupported Darwin Unix peer credential version")
    return DaemonPeer(uid=uid, pid=sock.getsockopt(sol_local, local_peerpid))
