"""The daemon's connections over a real socket of the test's own, with the operations stubbed."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ..support import between, helper_source, run_swift

_LINE_LIMIT = 4096

_HARNESS = r"""
// launchd starts the daemon with the default action for SIGPIPE.
signal(SIGPIPE, SIG_DFL)
/// What the helper answers; runs on the connection's thread.
var answer: ([String: Any]) -> [String: Any] = { ["id": $0["id"] as Any, "ok": true] }
func dispatchRouted(_ req: [String: Any]) -> [String: Any] { answer(req) }

func withAddress(_ body: (UnsafePointer<sockaddr>, socklen_t) -> Int32) {
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    withUnsafeMutableBytes(of: &address.sun_path) { $0[0] = UInt8(ascii: "s") }
    let status = withUnsafePointer(to: &address) { pointer in
        pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            body($0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    precondition(status == 0, String(cString: strerror(errno)))
}
let listener = socket(AF_UNIX, SOCK_STREAM, 0)
withAddress { bind(listener, $0, $1) }
precondition(listen(listener, 16) == 0)
func startServing() { Thread { acceptLoop(listenFD: listener) }.start() }

func client(sending text: String) -> Int32 {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    withAddress { connect(fd, $0, $1) }
    var patience = timeval(tv_sec: 10, tv_usec: 0)
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &patience, socklen_t(MemoryLayout<timeval>.size))
    let bytes = Array(text.utf8)
    precondition(write(fd, bytes, bytes.count) == bytes.count)
    return fd
}
/// The next reply line, or nil once the helper closed the connection.
func reply(_ fd: Int32) -> String? {
    var line: [UInt8] = [], byte: UInt8 = 0
    while true {
        let count = read(fd, &byte, 1)
        if count == 0 || (count < 0 && errno == ECONNRESET) { return nil }
        precondition(count == 1, "the helper neither answered nor closed the connection")
        if byte == 0x0A { return String(decoding: line, as: UTF8.self) }
        line.append(byte)
    }
}
func requireServing() {
    let fd = client(sending: "{\"id\": 77}\n")
    precondition(reply(fd)?.contains("77") == true)
    close(fd)
}
"""

_CASES = {
    "a client that left before it was accepted": r"""
close(client(sending: "{\"id\": 1}\n"))
startServing()
requireServing()
""",
    "a client that left before its reply": r"""
let taken = DispatchSemaphore(value: 0), left = DispatchSemaphore(value: 0)
let wentOn = DispatchSemaphore(value: 0)
answer = { request in
    if request["id"] as? Int == 1 { taken.signal(); left.wait() }
    if request["id"] as? Int == 2 { wentOn.signal() }
    return ["id": request["id"] as Any, "ok": true]
}
startServing()
let impatient = client(sending: "{\"id\": 1}\n{\"id\": 2}\n")
taken.wait()
close(impatient)
left.signal()
precondition(wentOn.wait(timeout: .now() + 10) == .success)
requireServing()
""",
    "a reply that is not JSON": r"""
// JSON has no infinity, but this number parses to one, and the reply echoes the id.
startServing()
let fd = client(sending: "{\"id\": -1e999}\n{\"id\": 2}\n")
precondition(reply(fd)?.contains("response not serializable") == true)
precondition(reply(fd)?.contains("\"ok\":true") == true)
close(fd)
requireServing()
""",
    "a request line that never ends": r"""
startServing()
let padded = "{\"id\": 5}"
let longest = client(sending: padded + String(repeating: " ", count: LIMIT - padded.count) + "\n")
precondition(reply(longest)?.contains("5") == true, "a line at the limit is served")
close(longest)
let endless = client(sending: String(repeating: " ", count: LIMIT + 1))
precondition(reply(endless) == nil)
close(endless)
requireServing()
""",
}


@pytest.mark.requires_host("darwin")
@pytest.mark.parametrize("checks", _CASES.values(), ids=_CASES.keys())
def test_helper_keeps_serving_after(tmp_path: Path, checks: str) -> None:
    server = helper_source("Server.swift")
    wire = re.sub(
        r"(?m)^let requestLineLimit = .*$",
        f"let requestLineLimit = {_LINE_LIMIT}",
        helper_source("Wire.swift"),
    )
    program = "\n".join(
        [
            wire,
            between(server, "func setCloseOnExec(", "func reportResponsiblePID("),
            between(server, "func acceptLoop("),
            _HARNESS,
            checks.replace("LIMIT", str(_LINE_LIMIT)),
            'print("passed")',
        ]
    )
    assert run_swift(tmp_path, program) == "passed"
