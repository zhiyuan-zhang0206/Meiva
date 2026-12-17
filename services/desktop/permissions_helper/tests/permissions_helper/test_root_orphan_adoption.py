# meiva:note
# A helper restart leaves the root it spawned alive and holding the run dir lock. The keeper must
# re-adopt that exact process (same uid, start time and executable) instead of reading it as a foreign
# lock, and must refuse anything it cannot prove. The custody logic is compiled in isolation and run
# against real processes; the wiring and the socket loop are pinned at the source level.
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from base.host.proc import run_bounded

_SWIFT = (Path(__file__).parents[2] / "helper" / "main.swift").read_text()
_START = "struct ProcessIdentity: Codable, Equatable {"
_END = "/// Owns the life of one meiva-root process"


def _custody_source() -> str:
    assert _START in _SWIFT and _END in _SWIFT
    return _START + _SWIFT.split(_START, 1)[1].split(_END, 1)[0]


_HARNESS = r"""
import Darwin
import Foundation

func spawn(_ argv: [String]) -> Process {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: argv[0])
    process.arguments = Array(argv.dropFirst())
    try! process.run()
    return process
}

// Wait for the image to be the expected executable: a freshly spawned child briefly shows its parent's.
func waitUntilVisible(_ pid: pid_t, executable: String) -> ProcessIdentity {
    for _ in 0 ..< 200 {
        if let probe = probeProcess(pid), probe.identity.executable == executable { return probe.identity }
        usleep(20_000)
    }
    fatalError("process never became visible")
}

let runDir = NSTemporaryDirectory() + "adopt-\(getpid())"
try! FileManager.default.createDirectory(atPath: runDir, withIntermediateDirectories: true)
let scenario = CommandLine.arguments[1]
let child = spawn(["/bin/sleep", "30"])
defer { child.terminate() }
let identity = waitUntilVisible(child.processIdentifier, executable: "/bin/sleep")

func verdict(_ adopted: ProcessIdentity?) -> String {
    adopted.map { "adopt:\($0.pid == child.processIdentifier ? "child" : "other")" } ?? "refuse"
}

switch scenario {
case "live-holder":
    RootCustodyRecord.store(identity, runDir: runDir)
    print(verdict(RootCustodyRecord.adoptable(runDir: runDir, lockPID: child.processIdentifier)))
case "unreadable-lock-pid":
    RootCustodyRecord.store(identity, runDir: runDir)
    print(verdict(RootCustodyRecord.adoptable(runDir: runDir, lockPID: nil)))
case "no-record":
    print(verdict(RootCustodyRecord.adoptable(runDir: runDir, lockPID: child.processIdentifier)))
case "reused-pid-start-time":
    var stale = identity
    stale.startSec -= 5
    RootCustodyRecord.store(stale, runDir: runDir)
    print(verdict(RootCustodyRecord.adoptable(runDir: runDir, lockPID: child.processIdentifier)))
case "reused-pid-executable":
    var stale = identity
    stale.executable = "/usr/bin/other"
    RootCustodyRecord.store(stale, runDir: runDir)
    print(verdict(RootCustodyRecord.adoptable(runDir: runDir, lockPID: child.processIdentifier)))
case "dead-record":
    RootCustodyRecord.store(identity, runDir: runDir)
    child.terminate()
    child.waitUntilExit()
    print(verdict(RootCustodyRecord.adoptable(runDir: runDir, lockPID: nil)))
case "descendant-holder":
    let parent = spawn(["/bin/bash", "-c", "/bin/sleep 30 & wait"])
    defer { parent.terminate() }
    let parentIdentity = waitUntilVisible(parent.processIdentifier, executable: "/bin/bash")
    var holder: pid_t = 0
    for _ in 0 ..< 200 {
        let out = Process()
        let pipe = Pipe()
        out.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        out.arguments = ["-P", "\(parent.processIdentifier)"]
        out.standardOutput = pipe
        try! out.run()
        out.waitUntilExit()
        let text = String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
        if let pid = pid_t(text.split(separator: "\n").first ?? "") { holder = pid; break }
        usleep(20_000)
    }
    RootCustodyRecord.store(parentIdentity, runDir: runDir)
    let adopted = RootCustodyRecord.adoptable(runDir: runDir, lockPID: holder)
    print(adopted.map { $0.pid == parent.processIdentifier ? "adopt:parent" : "adopt:other" } ?? "refuse")
case "unrelated-holder":
    let other = spawn(["/bin/sleep", "30"])
    defer { other.terminate() }
    _ = waitUntilVisible(other.processIdentifier, executable: "/bin/sleep")
    RootCustodyRecord.store(identity, runDir: runDir)
    print(verdict(RootCustodyRecord.adoptable(runDir: runDir, lockPID: other.processIdentifier)))
default:
    print("unknown scenario")
}
try? FileManager.default.removeItem(atPath: runDir)
"""


@pytest.fixture(scope="module")
def custody_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    swiftc = shutil.which("swiftc")
    assert swiftc is not None, "the darwin lane carries the Swift toolchain"
    work = tmp_path_factory.mktemp("root-orphan-adoption")
    (work / "custody.swift").write_text("import Darwin\nimport Foundation\n" + _custody_source())
    (work / "main.swift").write_text(_HARNESS)
    binary = work / "custody"
    result = run_bounded(
        [swiftc, "-O", str(work / "custody.swift"), str(work / "main.swift"), "-o", str(binary)],
        timeout=300,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.fail(f"the sliced custody logic does not compile:\n{result.stderr}")
    return binary


def _run(binary: Path, scenario: str) -> str:
    result = run_bounded([str(binary), scenario], timeout=60, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.requires_host("darwin")
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("live-holder", "adopt:child"),
        ("unreadable-lock-pid", "adopt:child"),
        ("descendant-holder", "adopt:parent"),
        ("no-record", "refuse"),
        ("reused-pid-start-time", "refuse"),
        ("reused-pid-executable", "refuse"),
        ("dead-record", "refuse"),
        ("unrelated-holder", "refuse"),
    ],
)
def test_orphan_custody_is_adopted_only_when_the_live_process_proves_it(
    custody_binary: Path, scenario: str, expected: str
) -> None:
    assert _run(custody_binary, scenario) == expected


def _keeper() -> str:
    return _SWIFT.split("// MARK: - Root keeper", 1)[1].split("// MARK: - Dispatch", 1)[0]


def test_every_keeper_entry_point_tries_adoption_before_declaring_a_foreign_lock() -> None:
    keeper = _keeper()
    held = keeper.split("case .held(let pid):", 1)[1].split("case .free:", 1)[0]
    assert held.index("adoptOrphanLocked(lockPID: pid)") < held.index('state = "conflict"')
    status = keeper.split("func status()", 1)[1].split("func requireStopped", 1)[0]
    assert "adoptOrphanLocked()" in status
    stop = keeper.split("func requestStop()", 1)[1].split("func reapExitedChildLocked", 1)[0]
    assert stop.index("adoptOrphanLocked()") < stop.index("root custody is foreign or lost")
    poll = keeper.split("private func pollConflict()", 1)[1].split(
        "private static func describeExit", 1
    )[0]
    assert "adoptOrphanLocked()" in poll
    spawn = keeper.split("private func attemptSpawn()", 1)[1].split(
        "private func adoptOrphanLocked", 1
    )[0]
    assert "RootCustodyRecord.store(" in spawn


def test_an_adopted_root_is_watched_by_identity_not_waitpid() -> None:
    keeper = _keeper()
    reap = keeper.split("func reapExitedChildLocked()", 1)[1].split("// MARK: Internals", 1)[0]
    assert "processMatches(adopted)" in reap
    assert reap.index("processMatches(adopted)") < reap.index("waitpid(pid, &exitStatus, WNOHANG)")
    assert "scheduleAdoptedWatch()" in keeper


def test_root_keeper_calls_never_wait_behind_desktop_automation() -> None:
    assert 'lightweightMethods: Set<String> = ["root_seed", "root_status", "root_stop"]' in _SWIFT
    serve = _SWIFT.split("func serve()", 1)[1].split("let lightweightMethods", 1)[0]
    assert "accept(" not in serve
    assert "automationQueue.runForever()" in serve
    route = _SWIFT.split("func dispatchRouted", 1)[1].split("func acceptLoop", 1)[0]
    assert "lightweightMethods.contains(method)" in route
    assert "automationQueue.run" in route
    accept = _SWIFT.split("func acceptLoop", 1)[1].split("func serveConnection", 1)[0]
    assert "Thread {" in accept
    assert "readLine(" not in accept
