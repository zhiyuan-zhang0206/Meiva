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
func dispatchRouted(_ req: [String: Any]) -> [String: Any] {
    if req["id"] as? Int == 9 { abandonedRan.signal() }
    return answer(req)
}
/// Request 9 comes from a client that has left before the helper could take it.
let abandonedRan = DispatchSemaphore(value: 0)
func requireAbandonedNotRun() {
    precondition(abandonedRan.wait(timeout: .now() + 0.5) == .timedOut, "ran a request of a client that left")
}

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

func send(_ fd: Int32, _ text: String) {
    let bytes = Array(text.utf8)
    precondition(write(fd, bytes, bytes.count) == bytes.count, "the helper closed the connection")
}
func client(sending text: String) -> Int32 {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    withAddress { connect(fd, $0, $1) }
    var patience = timeval(tv_sec: 10, tv_usec: 0), noSigpipe: Int32 = 1
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &patience, socklen_t(MemoryLayout<timeval>.size))
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigpipe, socklen_t(MemoryLayout<Int32>.size))
    send(fd, text)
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
close(client(sending: "{\"id\": 9}\n"))
startServing()
requireServing()
requireAbandonedNotRun()
""",
    "a client that left before its reply": r"""
let taken = DispatchSemaphore(value: 0), left = DispatchSemaphore(value: 0)
answer = { request in
    if request["id"] as? Int == 1 { taken.signal(); left.wait() }
    return ["id": request["id"] as Any, "ok": true]
}
startServing()
let impatient = client(sending: "{\"id\": 1}\n{\"id\": 9}\n")
taken.wait()
close(impatient)
left.signal()
requireAbandonedNotRun()
requireServing()
""",
    "signals during its reads and writes": r"""
var ignored = sigaction()  // without SA_RESTART: a blocked call returns EINTR, or a short count
ignored.__sigaction_u.__sa_handler = { _ in }
precondition(sigaction(SIGUSR1, &ignored, nil) == 0)
let long = (0..<20_000).map(String.init).joined(separator: " ")  // more than a socket holds
var connection: pthread_t?
answer = { connection = pthread_self(); return ["id": $0["id"] as Any, "text": long] }
func interrupt() { for _ in 0..<20 { usleep(2_000); pthread_kill(connection!, SIGUSR1) } }
startServing()
let fd = client(sending: "{\"id\": 1}\n")
precondition(reply(fd)?.contains(long) == true)
send(fd, "{\"id\":")
interrupt()
send(fd, " 2}\n")
interrupt()
let text = reply(fd) ?? "nothing"
precondition(text.contains("\"id\":2") && text.contains(long), "\(text.utf8.count) bytes of the reply")
close(fd)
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


# meiva:note
# The helper's log goes to whatever launchd or a shell gave it as stderr. Here that is a pipe nobody
# reads any more, and the first line logged is the refusal to run beside another instance.
@pytest.mark.requires_host("darwin")
def test_helper_survives_a_log_nobody_reads(tmp_path: Path) -> None:
    unreached = "".join(
        f"func {declaration} {{ fatalError() }}\n"
        for declaration in (
            "listenerExists(at path: String) -> Bool",
            "adoptChildren(forSocket path: String)",
            "registerPermissions()",
            "setCloseOnExec(_ fd: Int32, _ on: Bool) -> Bool",
            "startChildReaper()",
            "acceptLoop(listenFD: Int32)",
        )
    )
    checks = r"""
func socketPath() -> String { "s" }
func reportResponsiblePID() { }
func claimInstanceLock(socketPath: String) -> Bool { false }
signal(SIGPIPE, SIG_DFL)
var ends: [Int32] = [0, 0]
precondition(pipe(&ends) == 0 && close(ends[0]) == 0 && dup2(ends[1], 2) == 2)
print("passed"); fflush(stdout)
serve()
"""
    serve = between(helper_source("Server.swift"), "func serve() {", "final class AutomationQueue")
    program = "import AppKit\n" + helper_source("Wire.swift") + serve + unreached + checks
    assert run_swift(tmp_path, program) == "passed"
