"""The helper's detached children and its log, with real processes and files under the test's own
directory."""

from __future__ import annotations

from pathlib import Path

import pytest

from ..support import helper_source, run_swift


def _children() -> str:
    return helper_source("Wire.swift") + helper_source("Sessions.swift")


@pytest.mark.requires_host("darwin")
def test_child_that_exits_at_once_is_a_successful_spawn(tmp_path: Path) -> None:
    source = _children()
    assert source.count("posix_spawn(") == 1
    slow_look = r"""
/// `posix_spawn`, returning only once the child has exited. It stays unreaped, as it does until
/// the helper reaps it.
func spawnOutlived(_ pid: UnsafeMutablePointer<pid_t>, _ path: UnsafePointer<CChar>?,
                   _ actions: UnsafePointer<posix_spawn_file_actions_t?>,
                   _ attributes: UnsafePointer<posix_spawnattr_t?>,
                   _ argv: UnsafePointer<UnsafeMutablePointer<CChar>?>?,
                   _ environment: UnsafePointer<UnsafeMutablePointer<CChar>?>?) -> Int32 {
    let result = posix_spawn(pid, path!, actions, attributes, argv!, environment!)
    var info = siginfo_t()
    if result == 0 {
        while waitid(P_PID, id_t(pid.pointee), &info, WEXITED | WNOWAIT) != 0 { precondition(errno == EINTR) }
    }
    return result
}
"""
    checks = r"""
let before = Date().timeIntervalSince1970
let reply = try spawnProcess(["name": "quick", "argv": ["/usr/bin/true"], "env": [String: String](),
                              "cwd": "/", "stdout": CommandLine.arguments[1], "stderr": CommandLine.arguments[1]])
let pid = reply["pid"] as! pid_t
precondition(reply["reused"] as? Bool == false)
precondition(abs((reply["create_time"] as! Double) - before) < 60)
// It is known, seen as ended, and reaped.
let has = try sessionHas(["name": "quick"])
precondition(has["alive"] as? Bool == false)
var status: Int32 = 0
precondition(waitpid(pid, &status, WNOHANG) == -1 && errno == ECHILD, "the child was left a zombie")
print("passed")
"""
    program = source.replace("posix_spawn(", "spawnOutlived(") + slow_look + checks
    assert run_swift(tmp_path, program, str(tmp_path / "out")) == "passed"


# meiva:note
# A process hands an ignored signal on to its children, and a shell pipeline relies on SIGPIPE to end.
@pytest.mark.requires_host("darwin")
def test_child_does_not_inherit_the_ignored_sigpipe(tmp_path: Path) -> None:
    checks = r"""
signal(SIGPIPE, SIG_IGN)  // as `serve` does
let out = CommandLine.arguments[1]
let reply = try spawnProcess(["name": "piped", "argv": ["/bin/sh", "-c", "kill -PIPE $$; echo ignored"],
                              "env": [String: String](), "cwd": "/", "stdout": out, "stderr": out])
var status: Int32 = 0
precondition(waitpid(reply["pid"] as! pid_t, &status, 0) > 0)
precondition(status & 0x7f == SIGPIPE, "the child lived on: \(status)")
print("passed")
"""
    assert run_swift(tmp_path, _children() + checks, str(tmp_path / "out")) == "passed"


@pytest.mark.requires_host("darwin")
def test_helper_survives_a_log_it_cannot_write(tmp_path: Path) -> None:
    table = tmp_path / "children.json"
    _ = table.write_text("not a table")
    checks = r"""
// Each write to a log opened for reading fails, as it does on a full disk. The interpreter needs its
// own stderr back.
let interpreterLog = dup(2)
precondition(dup2(open("/dev/null", O_RDONLY), 2) == 2 && fputs("x", stderr) == EOF)
let adopted = ChildTable.load(CommandLine.arguments[1])
dup2(interpreterLog, 2)
precondition(adopted?.isEmpty == true)
print("passed")
"""
    assert run_swift(tmp_path, _children() + checks, str(table)) == "passed"
    assert (tmp_path / "children.json.corrupt").exists()


# meiva:note
# `FileHandle.write` raises an Objective-C exception, which Swift cannot catch, when the log cannot
# be written. One function owns the log so that no line can bring that back.
def test_every_log_line_goes_through_the_one_that_survives() -> None:
    from meiva_meta_harness.desktop.permissions_helper import lifecycle

    raising = [
        source.name
        for source in sorted(lifecycle.SWIFT_DIR.glob("*.swift"))
        if "FileHandle.standardError" in source.read_text()
    ]
    assert raising == []
