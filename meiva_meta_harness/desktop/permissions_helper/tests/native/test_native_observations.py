from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from base.host.proc import run_bounded

from ..support import NO_CHILDREN, between, helper_source, request_fields, run_swift


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swift") is None, reason="needs Swift on macOS"
)
def test_native_inventory_and_window_capture_identity(tmp_path: Path) -> None:
    desktop, screenshots = helper_source("Desktop.swift"), helper_source("Capture.swift")
    inventory = between(desktop, "func refreshAppKit(", "/// Explicit foreground activation")
    window = between(desktop, "func ownedWindow(", "// MARK: - Session, display")
    capture = between(
        screenshots, "private func captureCallback", "// MARK: - Region capture"
    ) + between(screenshots, "// MARK: - Window capture")
    region = between(screenshots, "func screencaptureRegion(", "// MARK: - Window capture")
    harness = r"""
import Foundation
import CoreGraphics
import CoreFoundation
enum OpError: Error { case bad(String) }
func activeOverlayID() -> Int? { nil }
func filteredRegion(_ region: CGRect, overlayID: Int) throws -> CGImage { fatalError("unexpected capture") }
var screenGranted = true
func CGPreflightScreenCaptureAccess() -> Bool { screenGranted }
class NSRunningApplication {
    let processIdentifier: pid_t
    let localizedName: String?
    let bundleIdentifier: String?
    let isTerminated = false
    init(_ pid: pid_t, _ name: String?, _ bundle: String?) {
        processIdentifier = pid; localizedName = name; bundleIdentifier = bundle
    }
}
class NSWorkspace {
    static let shared = NSWorkspace()
    var runningApplications = [NSRunningApplication(77, nil, "org.test.target")]
}
var windowRows: [[String: Any]] = [
    [kCGWindowLayer as String: 0, kCGWindowOwnerPID as String: Int(getpid()), kCGWindowNumber as String: 99,
     kCGWindowBounds as String: ["X": 0, "Y": 0, "Width": 200, "Height": 120]],
    [kCGWindowLayer as String: 0, kCGWindowOwnerPID as String: 77, kCGWindowNumber as String: 42,
     kCGWindowBounds as String: ["X": 30, "Y": 40, "Width": 80, "Height": 40],
     kCGWindowIsOnscreen as String: false],
    [kCGWindowLayer as String: 1, kCGWindowOwnerPID as String: 77, kCGWindowNumber as String: 43,
     kCGWindowBounds as String: ["X": 0, "Y": 0, "Width": 100, "Height": 100]]
]
func CGWindowListCopyWindowInfo(_ option: CGWindowListOption, _ id: CGWindowID) -> CFArray? {
    windowRows as CFArray
}
class SCApplication { let processID: pid_t; init(_ pid: pid_t) { processID = pid } }
class SCWindow {
    let windowID: UInt32
    let owningApplication: SCApplication?
    let frame: CGRect
    init(_ id: UInt32, _ pid: pid_t, _ frame: CGRect) {
        windowID = id; owningApplication = SCApplication(pid); self.frame = frame
    }
}
var contents: [[SCWindow]] = []
var captureCalls = 0
var mainCallbacks = false
var lateContent = false
class SCShareableContent {
    let windows: [SCWindow]
    init(_ rows: [SCWindow]) { windows = rows }
    static func getExcludingDesktopWindows(_ exclude: Bool, onScreenWindowsOnly: Bool,
                                          completionHandler: @escaping (SCShareableContent?, Error?) -> Void) {
        precondition(exclude && !onScreenWindowsOnly)
        captureCalls += 1
        let rows = contents.removeFirst()
        // Actually deliver on another queue: the production callback wait uses a lock and bounded run loop.
        if lateContent {
            DispatchQueue.global().asyncAfter(deadline: .now() + 5.1) { completionHandler(SCShareableContent(rows), nil) }
        } else if mainCallbacks {
            DispatchQueue.main.async { completionHandler(SCShareableContent(rows), nil) }
        } else {
            DispatchQueue.global().async { completionHandler(SCShareableContent(rows), nil) }
        }
    }
}
class SCContentFilter {
    let contentRect: CGRect
    let pointPixelScale: Float = 2
    init(desktopIndependentWindow: SCWindow) { contentRect = desktopIndependentWindow.frame }
}
class SCStreamConfiguration {
    var width = 0; var height = 0
    var showsCursor = true
    var ignoreShadowsSingleWindow = false
}
class CGImage {
    let width: Int; let height: Int
    init(_ width: Int, _ height: Int) { self.width = width; self.height = height }
}
class SCScreenshotManager {
    static func captureImage(contentFilter: SCContentFilter, configuration: SCStreamConfiguration,
                             completionHandler: @escaping (CGImage?, Error?) -> Void) {
        precondition(!configuration.showsCursor && configuration.ignoreShadowsSingleWindow)
        let image = CGImage(configuration.width, configuration.height)
        if mainCallbacks {
            DispatchQueue.main.async { completionHandler(image, nil) }
        } else {
            DispatchQueue.global().async { completionHandler(image, nil) }
        }
    }
}
class NSBitmapImageRep {
    enum FileType { case png }
    init(cgImage: CGImage) { }
    func representation(using: FileType, properties: [String: Any]) -> Data? { Data("inert PNG".utf8) }
}
"""
    checks = r"""
let apps = listApps()["apps"] as! [[String: Any]]
precondition(apps[0]["name"] is NSNull && apps[0]["bundle_id"] as? String == "org.test.target")
let unfiltered = try listWindows([:])["windows"] as! [[String: Any]]
precondition(unfiltered.count == 1)
let windows = try listWindows(["app": "org.test.target"])["windows"] as! [[String: Any]]
precondition(windows.count == 1 && windows[0]["w"] as? CGFloat == 80)
precondition(windows[0]["title"] is NSNull && windows[0]["on_screen"] as? Bool == false)
NSWorkspace.shared.runningApplications.append(NSRunningApplication(78, "Second", "org.test.target"))
do { _ = try listWindows(["app": "org.test.target"]); fatalError("ambiguous selector accepted") } catch OpError.bad { }
NSWorkspace.shared.runningApplications.removeLast()
screenGranted = false
do { _ = try listWindows([:]); fatalError("metadata permission ignored") } catch OpError.bad { }
screenGranted = true
let rect = CGRect(x: 30, y: 40, width: 100, height: 50)
let window = SCWindow(42, 77, rect)
let path = CommandLine.arguments[1]
let request: [String: Any] = ["pid": 77, "window_id": 42, "path": path]
contents = [[window], [window]]
let result = try capturedWindow(request)
precondition(result["width"] as? Int == 200 && result["height"] as? Int == 100)
precondition((result["origin"] as? [String: CGFloat])?["x"] == 30)
precondition(FileManager.default.fileExists(atPath: path))
try FileManager.default.removeItem(atPath: path)
mainCallbacks = true; contents = [[window], [window]]
_ = try capturedWindow(request)
try FileManager.default.removeItem(atPath: path)
mainCallbacks = false
lateContent = true; contents = [[window]]
do { _ = try capturedWindow(request); fatalError("late callback accepted") }
catch OpError.bad(let message) { precondition(message == "window capture timed out") }
Thread.sleep(forTimeInterval: 0.2)
precondition(!FileManager.default.fileExists(atPath: path))
lateContent = false
for fresh in [SCWindow(42, 78, rect), SCWindow(42, 77, CGRect(x: 31, y: 40, width: 100, height: 50))] {
    contents = [[window], [fresh]]
    do { _ = try capturedWindow(request); fatalError("changed identity/geometry accepted") } catch OpError.bad { }
    precondition(!FileManager.default.fileExists(atPath: path))
}
contents = [[SCWindow(42, 78, rect)]]
do { _ = try capturedWindow(request); fatalError("wrong owner accepted") } catch OpError.bad { }
screenGranted = false
do {
    _ = try screencaptureRegion(["x": 0, "y": 0, "w": 100, "h": 50, "path": path])
    fatalError("region capture permission ignored")
} catch OpError.bad { }
screenGranted = false; captureCalls = 0
do { _ = try capturedWindow(request); fatalError("capture permission ignored") } catch OpError.bad { }
precondition(captureCalls == 0)
print("native observations contract passed")
"""
    program = tmp_path / "observations.swift"
    program.write_text(
        harness + NO_CHILDREN + request_fields() + region + inventory + window + capture + checks
    )
    result = run_bounded(
        ["swift", str(program), str(tmp_path / "inert.png")],
        timeout=60,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "native observations contract passed"


# meiva:note
# `screencaptureRegion` with another program in place of the system capture tool, which gets `patience`
# seconds to finish and as many to end after each signal.
def _region_capture(tool: Path, patience: float) -> str:
    region = between(
        helper_source("Capture.swift"), "func screencaptureRegion(", "// MARK: - Window capture"
    )
    assert region.count("seconds: 15)") == region.count("within: 1)") == 1
    return r"""
import AppKit
func activeOverlayID() -> Int? { nil }
func filteredRegion(_ region: CGRect, overlayID: Int) throws -> CGImage { fatalError("no overlay") }
func CGPreflightScreenCaptureAccess() -> Bool { true }
let here = FileManager.default.currentDirectoryPath
func capture(_ name: String) throws -> [String: Any] {
    try screencaptureRegion(["x": 0, "y": 0, "w": 5, "h": 5, "path": here + "/" + name])
}
func failure(_ name: String) -> String {
    do { _ = try capture(name); fatalError("\(name) succeeded") } catch OpError.bad(let message) { return message }
    catch { fatalError("\(error)") }
}
""" + region.replace("/usr/sbin/screencapture", str(tool)).replace(
        "seconds: 15)", f"seconds: {patience})"
    ).replace("within: 1)", f"within: {patience})")


# meiva:note
# A real child stands in for the system capture tool. The helper serves one request at a time, so a
# tool that never ends would block every later request until the helper restarts. Once the request
# has failed the tool must be gone: it could still write the file. The real one handles signals, so it
# is asked to end before it is made to.
@pytest.mark.requires_host("darwin")
@pytest.mark.parametrize("obeys", [True, False], ids=["ends when asked", "ignores SIGTERM"])
def test_region_capture_gives_up_on_a_stuck_system_tool(tmp_path: Path, obeys: bool) -> None:
    on_sigterm = "touch asked; exit" if obeys else ""
    tool = tmp_path / "capture-tool"
    _ = tool.write_text(
        '#!/bin/sh\ncase "$3" in\n*/quick) printf png > "$3"; exit 0 ;;\n'
        "*/refused) exit 3 ;;\n*/ended) kill -TERM $$ ;;\nesac\n"
        f"trap '{on_sigterm}' TERM\necho $$ > tool.pid\n"
        "for _ in $(seq 100); do /bin/sleep 0.1; done\n"
    )
    tool.chmod(0o755)
    checks = r"""
let quick = try capture("quick")
precondition(quick["bytes"] as? Int == 3)
precondition(failure("refused") == "screencapture exited 3")
precondition(failure("ended") == "screencapture was ended by signal 15")
let began = Date()
precondition(failure("stuck").contains("did not finish"))
let text = try String(contentsOfFile: "tool.pid", encoding: .utf8)
let pid = pid_t(text.trimmingCharacters(in: .whitespacesAndNewlines))!
precondition(kill(pid, 0) == -1 && errno == ESRCH, "the stuck tool was left running")
precondition(waitpid(-1, nil, WNOHANG) == -1 && errno == ECHILD, "a tool was left unreaped")
precondition(Date().timeIntervalSince(began) < 8, "waited until the stuck tool ended by itself")
print("passed")
"""
    helper = helper_source("Wire.swift") + helper_source("Sessions.swift")
    program = helper + _region_capture(tool, patience=1.0) + checks
    assert run_swift(tmp_path, program) == "passed"
    assert (tmp_path / "asked").exists() == obeys


# meiva:note
# Reaping a child frees its pid for any other process, so a signal sent after that could end a
# stranger. The child here is scripted, to end exactly at the moments a real one cannot be made to.
@pytest.mark.requires_host("darwin")
def test_region_capture_never_signals_a_tool_it_has_reaped(tmp_path: Path) -> None:
    scripted = r"""
let tool: pid_t = 4242
var reaped = false
var signals: [Int32] = []
/// The wait status of a tool that has ended by this look, or nil while it runs.
var look: () -> Int32? = { nil }
let lastWait = DispatchSemaphore(value: 0)
func spawnDetachedChild(argv: [String], environment: [String: String], cwd: String,
                        stdoutPath: String, stderrPath: String) throws -> pid_t { tool }
func waitpid(_ pid: pid_t, _ status: UnsafeMutablePointer<Int32>?, _ options: Int32) -> pid_t {
    precondition(pid == tool && !reaped, "waited for a pid that is free")
    if options == 0 { lastWait.signal(); return pid }
    guard let end = look() else { return 0 }
    if end < 0 { errno = ECHILD; return -1 }
    reaped = true
    status!.pointee = end
    return pid
}
@discardableResult func kill(_ pid: pid_t, _ signal: Int32) -> Int32 {
    precondition(pid == tool && !reaped, "sent signal \(signal) to a pid that is free")
    signals.append(signal)
    return 0
}
func expect(_ sent: [Int32], reapedLater: Bool = false, _ what: String, whenLookedAt: @escaping () -> Int32?) {
    reaped = false; signals = []; look = whenLookedAt
    var outcome = "captured"
    do { _ = try capture("none") } catch OpError.bad(let message) { outcome = message } catch { fatalError() }
    precondition(outcome.contains(what) && signals == sent, "\(what): \(outcome), sent \(signals)")
    let later = lastWait.wait(timeout: .now() + (reapedLater ? 5 : 0.2)) == .success
    precondition(later == reapedLater, "\(what): waited for in the background: \(later)")
}
"""
    checks = r"""
expect([], "captured") { 0 }
// It ends while the look that finds it outlasts the time it had.
expect([], "captured") { usleep(100_000); return 0 }
expect([SIGTERM], "did not finish") { signals.isEmpty ? nil : 0 }
expect([SIGTERM, SIGKILL], "did not finish") { signals.count < 2 ? nil : SIGKILL }
// Stuck in the kernel: the request fails, and the tool is still reaped whenever it ends.
expect([SIGTERM, SIGKILL], reapedLater: true, "did not finish") { nil }
// Somebody else reaped it: its pid is free, and nothing is known about how it ended.
expect([], "could not wait") { -1 }
print("passed")
"""
    program = (
        helper_source("Wire.swift")
        + scripted
        + _region_capture(tmp_path / "none", patience=0.05)
        + checks
    )
    assert run_swift(tmp_path, program) == "passed"
