from __future__ import annotations

import os
import random
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from base.clock import Clock, ClockConfig, Timers
from base.clock.tests.manual_timers import ManualTimers
from base.host.proc import run_bounded
from meiva_meta_harness.desktop.permissions_helper.launchd_job import BoundedRunner, LaunchdFacts
from meiva_meta_harness.desktop.permissions_helper.lifecycle import (
    BuildEnv,
    HelperSources,
    InstallEnv,
)

# meiva:note
# The account these tests act as for launchd's purposes: macOS, this process's real user id (the
# plists a test writes are its own, which retirement checks for ownership) and an account home under
# the test's own directory, so the LaunchAgents directory is one the test can read back.
USER_ID = os.getuid()


def launchd_facts(home: Path) -> LaunchdFacts:
    return LaunchdFacts(uid=USER_ID, platform="darwin", user_home=home / "user")


# meiva:note
# What `launchctl print` answers for this home's helper job: a running job, or launchd's own
# "could not find service" (status 113). None for any other command, so a fake runner can chain it.
def launchctl_reply(
    cmd: Sequence[str], *, loaded: bool
) -> subprocess.CompletedProcess[bytes] | None:
    if cmd[:2] != ["launchctl", "print"]:
        return None
    if loaded:
        return subprocess.CompletedProcess(list(cmd), 0, b"pid = 321\n", b"")
    return subprocess.CompletedProcess(list(cmd), 113, b"", b"Could not find service")


# meiva:note
# The world a helper build reads, over the test's own `home`: this account's launchd facts, the
# runner the test hands in, timers the test moves by hand and the operating system's generator for
# the keychain password. The sources are the helper's own unless the test stages others.
def helper_build_env(
    home: Path,
    run: BoundedRunner,
    *,
    sources: HelperSources | None = None,
    timers: Timers | None = None,
) -> BuildEnv:
    config = ClockConfig("UTC", None)
    if timers is None:
        manual = ManualTimers()
        clock_timers, clock = manual, Clock(config, timers=manual, now=manual.now)
    else:
        clock_timers, clock = timers, Clock(config, timers=timers)
    env = BuildEnv(
        home=home,
        host_home=home / "host",
        facts=launchd_facts(home),
        run=run,
        timers=clock_timers,
        clock=clock,
        rng=random.SystemRandom(),
    )
    return env if sources is None else replace(env, sources=sources)


# meiva:note
# A runner for a test whose path runs no tool: a call is a failure.
def refuse_tools(
    cmd: Sequence[str], /, *, timeout: float, capture_output: bool = True
) -> subprocess.CompletedProcess[bytes]:
    del timeout, capture_output
    raise AssertionError(f"this test must not run {list(cmd)}")


def helper_install_env(build: BuildEnv, *, helper_port: int = 9223) -> InstallEnv:
    return InstallEnv(build=build, helper_port=helper_port, artifact_dir=None)


INPUT_HARNESS = r"""
import Foundation
import CoreGraphics
import CoreFoundation
enum OpError: Error { case bad(String) }
enum Thread {
    static var waits: [Double] = []
    /// What happens elsewhere while the input under test sleeps.
    static var during: () -> Void = {}
    static func sleep(forTimeInterval value: Double) { waits.append(value); during() }
}
var posted: [CGEvent] = []
var created = 0
var failAt = 0
var reads = 0
var cursorFailAt = 0
var cursorReadFails = false
var cursorScript: [CGPoint] = []
var cursorDefault = CGPoint(x: -8, y: 9)
var mainOrigin = CGPoint.zero
/// The modifiers the user is holding: macOS puts them on every new event.
var userHolds: CGEventFlags = []
func CGMainDisplayID() -> CGDirectDisplayID { 1 }
func CGDisplayBounds(_ id: CGDirectDisplayID) -> CGRect {
    CGRect(origin: mainOrigin, size: CGSize(width: 1000, height: 800))
}
class CGEvent {
    var type: CGEventType = .null
    var flags: CGEventFlags = userHolds
    var timestamp: UInt64 = 0
    var location: CGPoint = CGPoint(x: -8, y: 9)
    var button: CGMouseButton = .left
    var code: CGKeyCode = 0
    var clickState: Int64 = 0
    var wheels: [Int32] = []
    /// The Unicode payload, in UTF-16 units. An event without one types its key's own character.
    var units: [UInt16] = []
    init?() {
        created += 1
        if created == failAt { return nil }
    }
    /// A cursor read: scripted, never counted as an allocation.
    init?(cursorRead: Void) {
        reads += 1
        if cursorReadFails || reads == cursorFailAt { return nil }
        location = cursorScript.isEmpty ? cursorDefault : cursorScript.removeFirst()
    }
    convenience init?(mouseEventSource: Any?, mouseType: CGEventType,
                     mouseCursorPosition: CGPoint, mouseButton: CGMouseButton) {
        self.init(); type = mouseType; location = mouseCursorPosition; button = mouseButton
    }
    convenience init?(keyboardEventSource: Any?, virtualKey: CGKeyCode, keyDown: Bool) {
        self.init(); type = keyDown ? .keyDown : .keyUp; code = virtualKey
    }
    convenience init?(scrollWheelEvent2Source: Any?, units: CGScrollEventUnit, wheelCount: UInt32,
                      wheel1: Int32, wheel2: Int32, wheel3: Int32) {
        self.init(); type = .scrollWheel; wheels = [wheel1, wheel2, wheel3]
        precondition(wheelCount == 2 && units == .pixel)
    }
    convenience init?(source: Any?) { self.init(cursorRead: ()) }
    func keyboardSetUnicodeString(stringLength: Int, unicodeString: [UInt16]) {
        units = Array(unicodeString.prefix(stringLength))
    }
    func setIntegerValueField(_ field: CGEventField, value: Int64) { clickState = value }
    func post(tap: CGEventTapLocation) { posted.append(self) }
}
func reset() {
    posted = []; created = 0; failAt = 0; Thread.waits = []; Thread.during = {}; userHolds = []
    reads = 0; cursorFailAt = 0; cursorReadFails = false; cursorScript = []
    cursorDefault = CGPoint(x: -8, y: 9); stubCalls = 0
}

var stubCalls = 0
var monitorStarts = 0
var monitorStops = 0
func startHeldMouseMonitor() { monitorStarts += 1 }
func stopHeldMouseMonitor() { monitorStops += 1 }
var overlayStops = 0
func stopControlOverlay() { overlayStops += 1 }
var abortStops = 0
@discardableResult func stopCaptureIndicator() -> Bool { abortStops += 1; return true }
"""


# meiva:note
# For a slice that could start a child, in a test that must not.
NO_CHILDREN = r"""
func spawnDetachedChild(argv: [String], environment: [String: String], cwd: String,
                        stdoutPath: String, stderrPath: String) throws -> pid_t {
    fatalError("inert test must not spawn a process")
}
"""


# meiva:note
# One file of the helper's Swift module, by name: a test slices the file that owns what it runs.
def helper_source(name: str) -> str:
    from meiva_meta_harness.desktop.permissions_helper import lifecycle

    return (lifecycle.SWIFT_DIR / name).read_text()


# meiva:note
# `source` from `start` up to `end`, or to the end of the file when no `end` is named.
def between(source: str, start: str, end: str | None = None) -> str:
    assert start in source, start
    body = source.split(start, 1)[1]
    if end is None:
        return start + body
    assert end in body, end
    return start + body.split(end, 1)[0]


# meiva:note
# Run `source` as a Swift script in `tmp_path` (so a socket it binds there has a short relative
# path) and return what it printed. It must exit cleanly.
def run_swift(tmp_path: Path, source: str, *args: str) -> str:
    program = tmp_path / "program.swift"
    _ = program.write_text(source)
    result = run_bounded(
        ["swift", str(program), *args], timeout=90, capture_output=True, text=True, cwd=tmp_path
    )
    assert result.returncode == 0, f"exit {result.returncode}\n{result.stderr}"
    return result.stdout.strip()


def request_fields() -> str:
    return between(helper_source("Wire.swift"), "// MARK: - Request fields")


def input_bodies() -> str:
    return (
        request_fields()
        + between(
            helper_source("Desktop.swift"),
            "/// The pointer's live position",
            "// MARK: - Clipboard",
        )
        + between(
            helper_source("Input.swift"),
            "// MARK: - Events",
            "/// Post a synthetic mouse click",
        )
    )


# meiva:note
# The dispatcher, with the one operation error it names that is declared outside `INPUT_HARNESS`.
def dispatch_body() -> str:
    refused = between(
        helper_source("BackgroundInput.swift"),
        "struct BackgroundRefused",
        "/// How long one request",
    )
    return refused + between(
        helper_source("Server.swift"), "func dispatch(", "// MARK: - Single-instance guard"
    )


def dispatch_stubs(stubbed: list[str]) -> str:
    stubs = """
var trusted = true
func axTrustedOrPrompt() -> Bool { trusted }
func AXIsProcessTrusted() -> Bool { trusted }
func CGPreflightScreenCaptureAccess() -> Bool { false }
let axGrantError = "Accessibility grant missing"
/// Each badge request: the method, and how many events had been posted by then.
var holdCalls: [(method: String, postedBefore: Int)] = []
func holdIndicatorForInput(_ method: String, _ req: [String: Any]) {
    holdCalls.append((method, posted.count))
}
func requestHelperShutdown(runDir: String) throws -> [String: Any] { [:] }
"""
    for name in [*stubbed, "overlayShow", "overlayHide"]:
        stubs += (
            f"func {name}(_ req: [String: Any]) throws -> [String: Any] "
            "{ stubCalls += 1; return [:] }\n"
        )
    for name in ["listApps", "sessionInfo", "frontmostApp"]:
        stubs += f"func {name}() -> [String: Any] {{ stubCalls += 1; return [:] }}\n"
    return stubs


def _ignore_sigterm(_signum: int, _frame: object) -> None:
    pass


def _run_sleeper() -> None:
    import signal
    import sys
    import time

    signal.signal(signal.SIGTERM, _ignore_sigterm)
    if len(sys.argv) > 1:
        Path(sys.argv[1]).touch()
    time.sleep(60)


if __name__ == "__main__":
    _run_sleeper()
