from __future__ import annotations

import plistlib
import re
from pathlib import Path

import pytest

from base.host.proc import run_bounded

from ..support import between, dispatch_body, dispatch_stubs, helper_source, request_fields

_SOURCE = helper_source("BackgroundInput.swift")

# meiva:note
# Every accessibility function the compiled sources call, and the inert function that replaces it.
_INERT = {
    "AXUIElementCreateApplication": "ref",
    "AXUIElementGetPid": "inertGetPid",
    "AXUIElementSetMessagingTimeout": "inertTimeout",
    "AXUIElementCopyAttributeValue": "inertAttribute",
    "AXUIElementCopyMultipleAttributeValues": "inertBatch",
    "AXUIElementCopyActionNames": "inertActions",
    "AXUIElementCopyElementAtPosition": "inertHit",
    "AXUIElementPerformAction": "inertPerform",
    "AXUIElementIsAttributeSettable": "inertSettable",
    "AXUIElementSetAttributeValue": "inertSetAttribute",
}

# meiva:note
# A desktop with one app (pid 9001) and one window (ID 42, accessibility element 100). An element is
# a real but never queried reference whose number selects its row in `nodes`. The `CGEvent` here can
# only be a key press and can only be sent to a process, so a source that posts to the event tap or
# builds a mouse event does not compile. Time stands still except in an accessibility call and in a
# sleep. Every accessibility call must have been given its own timeout just before, on the reference
# it is made on: at most 2 s, never longer than the one before, and within the 8 s of the request.
_HARNESS = r"""
import Foundation
import CoreGraphics
import ApplicationServices
enum OpError: Error { case bad(String) }
struct UserAbort: Error { let position: CGPoint }
let userAbortMessage = "stopped by the user"

var clock: UInt64 = 1_000_000_000
func advance(_ seconds: Double) { clock += UInt64(seconds * 1e9) }
struct DispatchTime {
    let uptimeNanoseconds: UInt64
    static func now() -> DispatchTime { DispatchTime(uptimeNanoseconds: clock) }
}
enum Thread { static func sleep(forTimeInterval seconds: Double) { advance(seconds) } }

var parked = false
func cornerFailsafe() throws { if parked { throw UserAbort(position: .zero) } }
func releaseHeldMouseForStop(at point: CGPoint) { }
func takeHeldNotices() -> [[String: Any]] { [] }
func stopControlOverlay() { }
@discardableResult func stopCaptureIndicator() -> Bool { true }
func cursorPosition() throws -> [String: Any] { [:] }
func holdIndicator(axWindowFrame frame: CGRect?, pid: Int) { }
var stubCalls = 0

final class NSRunningApplication {
    let localizedName: String? = "Editor"
    let bundleIdentifier: String? = "test.editor"
    let processIdentifier: pid_t
    let bundleURL: URL?
    var isTerminated = false
    init(_ pid: pid_t, bundle: String? = nil) {
        processIdentifier = pid
        bundleURL = bundle.map { URL(fileURLWithPath: CommandLine.arguments[1] + "/" + $0) }
    }
}
/// The app in front, and what AppKit answers until it is refreshed.
var front: pid_t = 500
var cachedFront: pid_t = 500
var onRefresh: () -> Void = {}
func refreshAppKit() { cachedFront = front; onRefresh() }
final class NSWorkspace {
    static let shared = NSWorkspace()
    var runningApplications: [NSRunningApplication] = []
    var frontmostApplication: NSRunningApplication? { NSRunningApplication(cachedFront) }
}

var userHolds: CGEventFlags = []
var created = 0
var failAt = 0
final class CGEvent {
    let code: CGKeyCode
    let down: Bool
    var flags = userHolds  // a new event starts with what the user is holding
    var timestamp: UInt64 = 0
    var units: [UInt16] = []
    init?(keyboardEventSource: Any?, virtualKey: CGKeyCode, keyDown: Bool) {
        code = virtualKey; down = keyDown; created += 1
        if created == failAt { return nil }
    }
    func keyboardSetUnicodeString(stringLength: Int, unicodeString: [UInt16]) {
        precondition(stringLength == unicodeString.count); units = unicodeString
    }
    func postToPid(_ pid: pid_t) { posted.append((self, pid)); onAction() }
}
var posted: [(event: CGEvent, pid: pid_t)] = []
var mayPost = true
func CGPreflightPostEventAccess() -> Bool { mayPost }

var windowRows: [[String: Any]] = []
var windowReads = 0
var onWindowRead: () -> Void = {}
func CGWindowListCopyWindowInfo(_ option: CGWindowListOption, _ id: CGWindowID) -> CFArray? {
    precondition(option.contains(.optionOnScreenOnly))
    let rows = windowRows
    windowReads += 1; onWindowRead(); return rows as CFArray
}
func row(_ id: Int, _ frame: CGRect, pid: Int = 9001, layer: Int = 0) -> [String: Any] {
    [kCGWindowLayer as String: layer, kCGWindowOwnerPID as String: pid, kCGWindowNumber as String: id,
     kCGWindowBounds as String: ["X": frame.minX, "Y": frame.minY, "Width": frame.width, "Height": frame.height]]
}

struct Node {
    var role = "AXGroup"
    var title: String?
    var enabled: Bool?
    var actions: [String] = []
    var parent: pid_t? = 100
    var window: pid_t? = 100
    var topLevel: pid_t? = 100
    var frame: CGRect?
    var actionStatus = AXError.success
}
var nodes: [pid_t: Node] = [:]
var axWindows: [pid_t] = []
var focused: pid_t?
var hit: pid_t?
var hitPoints: [CGPoint] = []
var onHit: () -> Void = {}
var enableStatus = AXError.success
var enabled = 0
var onEnable: () -> Void = {}
var treeAppears = true
var performStatus = AXError.success
var performed: [(node: pid_t, action: String)] = []
var onAction: () -> Void = {}

func ref(_ number: pid_t) -> AXUIElement { AXUIElementCreateApplication(number) }
func number(_ element: AXUIElement) -> pid_t {
    var value: pid_t = 0
    precondition(AXUIElementGetPid(element, &value) == .success); return value
}
func inertGetPid(_ element: AXUIElement, _ pid: inout pid_t) -> AXError { preconditionFailure("not used") }

/// How long the app takes to answer one call; past the timeout of the call it does not answer.
var callCost = 0.0
var requestStart: UInt64 = 0
var timeouts: [Float] = []
var bounded: (element: AXUIElement, timeout: Double)?
/// Called with the attribute after each read of one, before the caller has the answer.
var onRead: (String) -> Void = { _ in }
@discardableResult func inertTimeout(_ element: AXUIElement, _ timeout: Float) -> AXError {
    precondition(timeout > 0 && timeout <= timeouts.last ?? 2, "timeout \(timeout) after \(timeouts)")
    precondition(Double(clock - requestStart) / 1e9 + Double(timeout) <= 8.001, "timeout past the budget")
    timeouts.append(timeout); bounded = (element, (Double(timeout) * 1000).rounded(.down) / 1000)
    return .success
}
func answers(_ element: AXUIElement) -> Bool {
    guard let call = bounded, call.element === element
    else { preconditionFailure("a call to \(number(element)) without a timeout of its own") }
    bounded = nil; advance(min(callCost, call.timeout)); return callCost <= call.timeout
}
@discardableResult func inertAttribute(_ element: AXUIElement, _ attribute: CFString,
                                       _ result: inout CFTypeRef?) -> AXError {
    guard answers(element) else { return .cannotComplete }
    let id = number(element)
    switch attribute as String {
    case kAXWindowsAttribute: precondition(id == 9001); result = axWindows.map(ref) as CFArray
    case kAXFocusedWindowAttribute: precondition(id == 9001); result = focused.map(ref)
    case kAXMainWindowAttribute: precondition(id == 9001)
    case kAXChildrenAttribute: result = (treeAppears ? [ref(1)] : []) as CFArray
    default: preconditionFailure("unexpected attribute \(attribute)")
    }
    onRead(attribute as String)
    return result == nil ? .noValue : .success
}
func inertBatch(_ element: AXUIElement, _ attributes: CFArray, _ options: AXCopyMultipleAttributeOptions,
                _ result: inout CFArray?) -> AXError {
    guard answers(element) else { return .cannotComplete }
    guard let node = nodes[number(element)] else { return .invalidUIElement }
    var missing = AXError.noValue
    result = (attributes as! [String]).map { name -> AnyObject in
        var value: AnyObject?
        switch name {
        case kAXRoleAttribute: value = node.role as NSString
        case kAXTitleAttribute: value = node.title as NSString?
        case kAXEnabledAttribute: value = node.enabled as NSNumber?
        case kAXParentAttribute: value = node.parent.map(ref)
        case kAXWindowAttribute: value = node.window.map(ref)
        case kAXTopLevelUIElementAttribute: value = node.topLevel.map(ref)
        case kAXPositionAttribute:
            value = node.frame.flatMap { var at = $0.origin; return AXValueCreate(.cgPoint, &at) }
        case kAXSizeAttribute: value = node.frame.flatMap { var size = $0.size; return AXValueCreate(.cgSize, &size) }
        default: value = nil
        }
        return value ?? AXValueCreate(.axError, &missing)!
    } as CFArray
    (attributes as! [String]).forEach(onRead)
    return .success
}
func inertActions(_ element: AXUIElement, _ result: inout CFArray?) -> AXError {
    guard answers(element) else { return .cannotComplete }
    let node = nodes[number(element)]!
    if node.actionStatus == .success { result = node.actions as CFArray }
    return node.actionStatus
}
func inertHit(_ app: AXUIElement, _ x: Float, _ y: Float, _ result: inout AXUIElement?) -> AXError {
    precondition(number(app) == 9001)
    guard answers(app) else { return .cannotComplete }
    hitPoints.append(CGPoint(x: Double(x), y: Double(y)))
    result = hit.map(ref); onHit(); return hit == nil ? .noValue : .success
}
func inertPerform(_ element: AXUIElement, _ action: CFString) -> AXError {
    performed.append((number(element), action as String)); onAction()
    return answers(element) ? performStatus : .cannotComplete
}
func inertSettable(_ element: AXUIElement, _ attribute: CFString, _ settable: inout DarwinBoolean) -> AXError {
    preconditionFailure("not used")
}
func inertSetAttribute(_ element: AXUIElement, _ attribute: CFString, _ value: CFTypeRef) -> AXError {
    precondition(attribute as String == "AXManualAccessibility" && number(element) == 9001)
    guard answers(element) else { return .cannotComplete }
    enabled += 1; onEnable(); return enableStatus
}

/// Each badge request: the window, and how many actions and events had gone out by then.
struct Hold { let window: IndicatorWindow; let after: Int }
var holds: [Hold] = []
struct Indicator {
    func hold(_ window: IndicatorWindow, seconds: Double) {
        holds.append(Hold(window: window, after: performed.count + posted.count))
    }
}
let captureIndicator = Indicator()
let indicatorHoldSeconds = 10.0
"""

_CHECKS = r"""
let home = CGRect(x: 300, y: 200, width: 800, height: 600)
func place(_ frame: CGRect) { windowRows = [row(42, frame)]; nodes[100]!.frame = frame }
/// The app quits and starts again under the same PID.
func run(bundle: String?) {
    NSWorkspace.shared.runningApplications.first?.isTerminated = true
    NSWorkspace.shared.runningApplications = [NSRunningApplication(9001, bundle: bundle)]
}
/// A window with one enabled button (200) under the point, focused, with another app in front.
func reset(bundle: String? = "native") {
    run(bundle: bundle)
    nodes = [100: Node(role: "AXWindow", actions: ["AXRaise"], parent: 9001, window: nil),
             200: Node(role: "AXButton", title: "Save", enabled: true, actions: ["AXShowMenu", "AXPress"])]
    place(home); axWindows = [100]; focused = 100; hit = 200
    performStatus = .success; enableStatus = .success; treeAppears = true; callCost = 0
    onAction = {}; onEnable = {}; onHit = {}; onWindowRead = {}; onRefresh = {}; onRead = { _ in }
    front = 500; cachedFront = 500; userHolds = []; failAt = 0; mayPost = true; parked = false; trusted = true
    clear()
}
/// Window 42 closes, and window 43 of the app opens exactly in its place.
func replaceWindow() {
    windowRows = [row(43, home)]; axWindows = [101]; focused = 101
    nodes[101] = nodes[100]
    nodes[200]!.parent = 101; nodes[200]!.window = 101; nodes[200]!.topLevel = 101
}
let quit = { NSWorkspace.shared.runningApplications[0].isTerminated = true }
/// `count` more accessibility windows, listed before the one that matches.
func addWindows(_ count: pid_t) {
    for id in 101..<101 + count { nodes[id] = Node(frame: .zero) }
    axWindows = Array(101..<101 + count) + [100]
}
func clear() {
    performed = []; posted = []; holds = []; hitPoints = []; holdCalls = []
    created = 0; enabled = 0; windowReads = 0
}
func send(_ method: String, _ extra: [String: Any]) -> [String: Any] {
    requestStart = clock; timeouts = []; bounded = nil
    return dispatch(["id": 1, "method": method, "pid": 9001, "window_id": 42].merging(extra) { $1 })
}
let point: [String: Any] = ["x": 10, "y": 20]
func done(_ method: String, _ extra: [String: Any], line: Int = #line) -> [String: Any] {
    let reply = send(method, extra)
    precondition(reply["ok"] as? Bool == true, "line \(line): \(reply)")
    let result = reply["result"] as! [String: Any]
    precondition(result["pid"] as? Int == 9001 && result["window_id"] as? Int == 42, "line \(line)")
    // The badge goes on the target window once, before the first action, never by screen position.
    precondition(holds.count == 1 && holds[0].window == IndicatorWindow(pid: 9001, windowID: 42), "line \(line)")
    precondition(holds[0].after == 0 && holdCalls.isEmpty, "line \(line)")
    return result
}
func untouched(_ line: Int) {
    precondition(performed.isEmpty && posted.isEmpty && holds.isEmpty && holdCalls.isEmpty, "line \(line): acted")
}
func refused(_ reason: String, _ method: String, _ extra: [String: Any], line: Int = #line) {
    let reply = send(method, extra)
    precondition(reply["ok"] as? Bool == false && reply["error_code"] as? String == "background_refused",
                 "line \(line): \(reply)")
    let message = reply["error"] as! String
    precondition(message.hasPrefix("background_refused/\(reason): "), "line \(line): \(message)")
    precondition(!message.contains("s3cret"), "line \(line): text echoed")
    untouched(line)
}
/// A malformed request, a missing grant or an app that does not answer: also without effect, but not a
/// background refusal.
func rejected(_ part: String, _ method: String, _ extra: [String: Any], line: Int = #line) {
    let reply = send(method, extra)
    precondition(reply["ok"] as? Bool == false && reply["error_code"] == nil, "line \(line): \(reply)")
    let message = reply["error"] as! String
    precondition(message.contains(part) && !message.contains("s3cret"), "line \(line): \(message)")
    untouched(line)
}
func timedOut(_ method: String, _ extra: [String: Any], line: Int = #line) {
    rejected("the app did not answer within 8.0 s", method, extra, line: line)
}
/// The user's stop, seen after `events` key events had gone out.
func aborted(_ method: String, _ extra: [String: Any], after events: Int = 0, line: Int = #line) {
    let reply = send(method, extra)
    precondition(reply["ok"] as? Bool == false && reply["error_code"] as? String == "user_abort",
                 "line \(line): \(reply)")
    precondition(posted.count == events && performed.isEmpty, "line \(line): \(posted.count) events")
}
"""

_CLICK_CHECKS = r"""
reset()
var result = done("bg_click", point)
precondition(performed.count == 1 && performed[0] == (200, "AXPress") && posted.isEmpty)
precondition(hitPoints == [CGPoint(x: 310, y: 220)] && enabled == 0 && windowReads == 2)
precondition(Set(result.keys) == ["pressed", "role", "label", "frontmost_changed", "pid", "window_id"])
precondition(result["pressed"] as? Bool == true && result["frontmost_changed"] as? Bool == false)
precondition(result["role"] as? String == "AXButton" && result["label"] as? String == "Save")

// A window that only moved, here onto a display up-left of the main one, is hit where it is now.
reset(); place(home.offsetBy(dx: -1500, dy: -900))
let sized: [String: Any] = ["x": 10, "y": 20, "expected_width": 800, "expected_height": 600]
_ = done("bg_click", sized)
precondition(hitPoints == [CGPoint(x: -1190, y: -680)] && performed.count == 1)
// The size may differ by the tolerance (1 pt unless given) and no more.
for (width, height, tolerance, same) in [(801.0, 599.5, nil, true), (801.5, 600.0, nil, false),
    (800.0, 598.0, nil, false), (802.5, 597.5, 2.5, true), (802.5, 597.0, 2.5, false),
    (800.0, 600.0, 0.0, true), (800.1, 600.0, 0.0, false)] as [(Double, Double, Double?, Bool)] {
    reset()
    var fields: [String: Any] = ["x": 10, "y": 20, "expected_width": width, "expected_height": height]
    if let tolerance = tolerance { fields["size_tolerance"] = tolerance }
    if same { _ = done("bg_click", fields) } else { refused("window_changed", "bg_click", fields) }
}

// The window list no longer has this window on screen as a normal window of this running app.
reset(); windowRows = []; refused("window_gone", "bg_click", point)
reset(); windowRows = [row(43, home)]; refused("window_gone", "bg_click", point)
reset(); windowRows = [row(42, home, pid: 9002)]; refused("window_gone", "bg_click", point)
reset(); windowRows = [row(42, home, layer: 3)]; refused("window_gone", "bg_click", point)
reset(); NSWorkspace.shared.runningApplications = []; refused("window_gone", "bg_click", point)
reset(); quit(); refused("window_gone", "bg_click", point)

// Exactly one accessibility window must match, to 1 pt, and match no other window as well.
reset(); axWindows = []; refused("window_ambiguous", "bg_click", point)
reset(); nodes[100]!.frame = nil; refused("window_ambiguous", "bg_click", point)
for off in [home.offsetBy(dx: 1.5, dy: 0), home.offsetBy(dx: 0, dy: 1.5),
            CGRect(x: 300, y: 200, width: 801.5, height: 600), CGRect(x: 300, y: 200, width: 800, height: 601.5)] {
    reset(); nodes[100]!.frame = off; refused("window_ambiguous", "bg_click", point)
}
reset(); nodes[101] = nodes[100]; axWindows = [100, 101]; refused("window_ambiguous", "bg_click", point)
reset(); windowRows = [row(42, home), row(43, home)]; refused("window_ambiguous", "bg_click", point)
reset(); nodes[101] = nodes[100]; nodes[101]!.frame = home.offsetBy(dx: 40, dy: 40); axWindows = [101, 100]
windowRows = [row(43, home.offsetBy(dx: 40, dy: 40)), row(42, home.offsetBy(dx: 0.5, dy: 0))]
_ = done("bg_click", point)
// A floating panel, or a window of another app, that covers it exactly is not another candidate.
reset(); windowRows = [row(43, home, layer: 3), row(44, home, pid: 9002), row(42, home)]
_ = done("bg_click", point)
// Windows at x = 0 and 2 against accessibility windows at 0 and 1: the first has two candidates, and
// the only candidate of the second is one of the first as well.
for id in [42, 43] {
    reset(); nodes[101] = nodes[100]; axWindows = [100, 101]
    windowRows = [row(42, home), row(43, home.offsetBy(dx: 2, dy: 0))]
    nodes[101]!.frame = home.offsetBy(dx: 1, dy: 0)
    refused("window_ambiguous", "bg_click", ["x": 10, "y": 20, "window_id": id])
}
// Both directions use the same look at the window list: a window that was on top of this one then
// still counts after it moved away, and this one is not found where it moved to since.
reset(); windowRows = [row(42, home), row(43, home)]; onWindowRead = { windowRows = [row(42, home)] }
refused("window_ambiguous", "bg_click", point)
reset(); onWindowRead = { place(home.offsetBy(dx: 40, dy: 0)) }; refused("window_ambiguous", "bg_click", point)

// Another window that takes the place of this one right after the first look is matched in its stead, and
// everything but the window list agrees with it.
reset(); onWindowRead = replaceWindow; refused("window_gone", "bg_click", point); precondition(hitPoints.count == 1)
reset(); onWindowRead = { replaceWindow(); windowRows.append(row(42, home)) }
refused("window_ambiguous", "bg_click", point); precondition(hitPoints.count == 1)

// What changed while the control was looked up is seen before the press.
reset(); onHit = { place(home.offsetBy(dx: 40, dy: 0)) }; refused("window_changed", "bg_click", point)
reset(); onHit = { nodes[100]!.frame!.size.width -= 100 }; refused("window_changed", "bg_click", point)
reset(); onHit = { quit() }; refused("window_gone", "bg_click", point)
reset(); onHit = { parked = true }; aborted("bg_click", point); untouched(#line)
// So is what changed while the app answered the last question, where the window is now.
func lastRead(_ change: @escaping () -> Void) {
    reset(); onRead = { if $0 == kAXPositionAttribute && !hitPoints.isEmpty { change() } }
}
lastRead { parked = true }; aborted("bg_click", point); untouched(#line)
lastRead { quit() }; refused("window_gone", "bg_click", point)
lastRead { advance(8) }; timedOut("bg_click", point)

// What is under the point belongs to another window of the app, (a menu) to none, or to a sheet, whose
// window is the one it is attached to.
reset(); nodes[200]!.window = 101; refused("covered_by_same_app", "bg_click", point)
reset(); nodes[200]!.window = nil; refused("covered_by_same_app", "bg_click", point)
reset(); nodes[200]!.topLevel = 150; refused("covered_by_same_app", "bg_click", point)
reset(); nodes[200]!.topLevel = nil; _ = done("bg_click", point)
// The hit test stops at a real sheet, which has no top-level element, and gives none of its buttons.
reset(); nodes[200] = Node(role: "AXSheet", topLevel: nil); refused("covered_by_same_app", "bg_click", point)

// The nearest element that offers a press, up to eight levels above the hit and below the window.
func chain(pressableAt level: pid_t, of count: pid_t) {
    reset(); hit = 300
    for step in 0...count {
        nodes[300 + step] = Node(title: "level \(step)", actions: step == level ? ["AXPress"] : [],
                                 parent: step == count ? 100 : 301 + step)
    }
}
for level in [1, 8] as [pid_t] {
    chain(pressableAt: level, of: 8)
    precondition(done("bg_click", point)["label"] as? String == "level \(level)" && performed[0].node == 300 + level)
}
chain(pressableAt: 9, of: 9); refused("no_press_action", "bg_click", point)
// Every element on the way up must belong to the window, not only the one under the point.
chain(pressableAt: 1, of: 2); nodes[301]!.window = 101; refused("covered_by_same_app", "bg_click", point)
chain(pressableAt: 1, of: 2); nodes[301]!.topLevel = 150; refused("covered_by_same_app", "bg_click", point)
chain(pressableAt: 2, of: 2); nodes[301]!.window = 101; refused("covered_by_same_app", "bg_click", point)
for level in [1, 2] as [pid_t] {
    chain(pressableAt: level, of: 2); nodes[301]!.role = "AXSheet"; nodes[301]!.topLevel = nil
    refused("covered_by_same_app", "bg_click", point)
}
chain(pressableAt: 99, of: 2); refused("no_press_action", "bg_click", point)
reset(); hit = nil; refused("no_press_action", "bg_click", point)
// A window that offers a press is still never pressed, whether reached from below or hit directly.
chain(pressableAt: 99, of: 2); nodes[100]!.actions = ["AXPress"]; refused("no_press_action", "bg_click", point)
reset(); nodes[100]!.actions = ["AXPress"]; hit = 100; refused("no_press_action", "bg_click", point)

// A disabled control is the answer; the enabled one around it is not pressed in its place.
reset(); nodes[200]!.enabled = false; refused("element_disabled", "bg_click", point)
chain(pressableAt: 1, of: 2); nodes[301]!.enabled = false; nodes[302]!.actions = ["AXPress"]
refused("element_disabled", "bg_click", point)
// Also when it offers no press while it is disabled.
chain(pressableAt: 1, of: 2); nodes[300]!.enabled = false; refused("element_disabled", "bg_click", point)
reset(); nodes[200]!.enabled = nil; _ = done("bg_click", point)

// An element may have no actions. One that cannot be read does not make its parent the answer.
for status in [AXError.noValue, .attributeUnsupported] {
    chain(pressableAt: 1, of: 2); nodes[300]!.actionStatus = status; _ = done("bg_click", point)
    precondition(performed[0].node == 301)
}
for status in [AXError.cannotComplete, .invalidUIElement, .failure] {
    chain(pressableAt: 1, of: 2); nodes[300]!.actionStatus = status
    rejected("could not read the actions at this point: AXError \(status.rawValue)", "bg_click", point)
}
reset(); nodes[200] = nil; rejected("could not read the element", "bg_click", point)

// A point outside the window never reaches the hit test.
for (x, y) in [(-0.5, 20.0), (10.0, -1.0), (800.0, 20.0), (10.0, 600.0)] {
    reset(); refused("unsupported_input", "bg_click", ["x": x, "y": y]); precondition(hitPoints.isEmpty)
}
reset(); _ = done("bg_click", ["x": 0, "y": 599.5])

// Once the press was attempted, a failure is an ordinary one: it may have run.
reset(); performStatus = .cannotComplete
result = done("bg_click", point)
precondition(result["pressed"] as? Bool == false && result["unanswered"] as? Bool == true && performed.count == 1)
reset(); performStatus = .actionUnsupported
let failed = send("bg_click", point)
precondition(failed["ok"] as? Bool == false && failed["error_code"] == nil && performed.count == 1)
precondition((failed["error"] as! String).contains("AXError \(AXError.actionUnsupported.rawValue)"))
reset(); onAction = { front = 9001 }
precondition(done("bg_click", point)["frontmost_changed"] as? Bool == true)
// The app that was already in front before the press did not change anything.
reset(); front = 9001
precondition(done("bg_click", point)["frontmost_changed"] as? Bool == false)

// Chromium builds its accessibility tree on request, once per process.
// Chrome does not know the request and has the tree anyway: it is pressed like any other app, without a wait.
func refusing(_ change: () -> Void = {}) {
    reset(bundle: "electron"); enableStatus = .attributeUnsupported; change()
}
refusing(); _ = done("bg_click", point)
precondition(performed[0].node == 200 && enabled == 1 && windowReads == 2 && clock == requestStart)
// There, a page with nothing to press at the point, or a window that cannot be told apart, is just that.
refusing { nodes[200] = Node(role: "AXWebArea") }; refused("no_press_action", "bg_click", point)
refusing { nodes[100]!.frame = .zero }; refused("window_ambiguous", "bg_click", point)
// Only an app that refuses and has no tree is out of reach: no window, no element at the point, or none
// but the window itself.
refusing { axWindows = [] }; refused("ax_unavailable", "bg_click", point)
refusing { hit = nil }; refused("ax_unavailable", "bg_click", point)
refusing { hit = 100 }; refused("ax_unavailable", "bg_click", point)
refusing { callCost = 3 }; refused("ax_unavailable", "bg_click", point); precondition(timeouts == [2, 2])
// The same gaps in an app that agreed are not about accessibility being off.
reset(bundle: "electron"); axWindows = []; refused("window_ambiguous", "bg_click", point)
reset(bundle: "electron"); hit = nil; refused("no_press_action", "bg_click", point)
reset(bundle: "electron"); hit = 100; refused("no_press_action", "bg_click", point)
// The window moved while the tree was being built: it is found again.
reset(bundle: "electron"); onEnable = { place(home.offsetBy(dx: 5, dy: 7)) }
_ = done("bg_click", point)
precondition(enabled == 1 && hitPoints == [CGPoint(x: 315, y: 227)])
// Its size, and with it the point, is checked again then.
reset(bundle: "electron"); onEnable = { place(home.insetBy(dx: 50, dy: 0)) }
refused("window_changed", "bg_click", sized); precondition(enabled == 1)
reset(bundle: "electron"); onEnable = { place(CGRect(x: 300, y: 200, width: 800, height: 15)) }
refused("unsupported_input", "bg_click", point)
// An app may show no accessibility window at all before.
reset(bundle: "electron"); axWindows = []; onEnable = { axWindows = [100] }; _ = done("bg_click", point)
// A request that is refused anyway does not turn it on.
for wrong in [sized.merging(["expected_width": 700]) { $1 }, ["x": 900, "y": 20]] as [[String: Any]] {
    reset(bundle: "electron")
    refused(wrong.count == 2 ? "unsupported_input" : "window_changed", "bg_click", wrong)
    precondition(enabled == 0)
}
reset(bundle: "electron"); windowRows = []; refused("window_gone", "bg_click", point); precondition(enabled == 0)
reset(bundle: "electron"); _ = done("bg_click", point); precondition(enabled == 1)
clear(); _ = done("bg_click", point); precondition(enabled == 0)
// A new process that got the PID of one that quit is asked again.
run(bundle: "electron"); clear(); _ = done("bg_click", point); precondition(enabled == 1)

// An app that refuses is not recorded in place of one whose elements are still known; one that agrees is.
reset(bundle: "electron")
for pid in 1...pid_t(axTableLimit) {
    axElementTables[pid] = [:]; recordAXWalk(NSRunningApplication(pid, bundle: nil))
}
enableStatus = .attributeUnsupported; _ = done("bg_click", point)
precondition(axElementTables.count == axTableLimit && axElementTables[1] != nil)
enableStatus = .success; clear(); _ = done("bg_click", point)
precondition(axElementTables[1] == nil && axElementTables[2] != nil)

// All calls of a request share 8 s, and one that still has time waits at most 2 s. Whichever question the
// time runs out on, its missing answer is not taken for one: the windows, the element at the point, what
// it is, its actions, or where the window is now. Timeouts are cut to whole milliseconds here.
for cost in [1.5, 1.5001] {
    for others in 0...5 as ClosedRange<pid_t> {
        reset(); addWindows(others); callCost = cost; timedOut("bg_click", point)
        precondition(timeouts.count == 6 && timeouts[5] <= 0.5 && clock - requestStart <= 8_000_000_000)
    }
}
reset(); addWindows(5); axWindows.removeLast(); callCost = 1.5; timedOut("bg_click", point)
precondition(timeouts == [2, 2, 2, 2, 2, 0.5] && clock - requestStart == 8_000_000_000)
// After turning accessibility on, it can be the list of windows.
reset(bundle: "electron"); callCost = 1.9; timedOut("bg_click", point)
precondition(enabled == 1 && timeouts.count == 5)
// The wait for a Chromium tree, otherwise over after a second, ends then as well.
reset(bundle: "electron"); treeAppears = false; callCost = 0.6
timedOut("bg_click", point); precondition(enabled == 1 && timeouts.last! < 0.6)
// It is on by then, for this process only: the next one with its PID is asked again, and waited for.
reset(bundle: "electron"); treeAppears = false; _ = done("bg_click", point)
precondition(clock - requestStart == 1_000_000_000)
reset(); callCost = 3; refused("window_ambiguous", "bg_click", point); precondition(timeouts == [2])
reset(); callCost = 0.5; _ = done("bg_click", point); precondition(timeouts.count == 7)

// A malformed request is told so before the window is looked for.
reset()
rejected("x must be", "bg_click", ["y": 1])
rejected("y must be", "bg_click", ["x": 1, "y": true])
rejected("pid must be", "bg_click", ["x": 1, "y": 1, "pid": "9001"])
rejected("window_id must be", "bg_click", ["x": 1, "y": 1, "window_id": 0])
rejected("expected_height must be", "bg_click", ["x": 1, "y": 1, "expected_width": 800])
rejected("expected_width must be", "bg_click", ["x": 1, "y": 1, "size_tolerance": 2])
rejected("size_tolerance", "bg_click", sized.merging(["size_tolerance": -1]) { $1 })
rejected("unknown field: button", "bg_click", ["x": 1, "y": 1, "button": "right"])
precondition(windowReads == 0)
print("passed")
"""

_KEYBOARD_CHECKS = r"""
/// The events of a reply, checked to be down/up pairs for the target process, as (key, text).
func presses(_ line: Int = #line) -> [(key: Int, text: String)] {
    precondition(posted.count % 2 == 0 && performed.isEmpty, "line \(line)")
    return stride(from: 0, to: posted.count, by: 2).map { index in
        let (down, up) = (posted[index].event, posted[index + 1].event)
        precondition(down.down && !up.down && down.code == up.code && down.units == up.units, "line \(line)")
        precondition(down.flags == up.flags && down.units.count <= 2, "line \(line)")
        precondition(posted[index].pid == 9001 && posted[index + 1].pid == 9001 && down.timestamp > 0, "line \(line)")
        return (Int(down.code), String(decoding: down.units, as: UTF16.self))
    }
}
// The user is holding Command for the app in front; the text must not turn into shortcuts.
reset(); userHolds = .maskCommand
var result = done("bg_type", ["text": "s\u{4E2D}\n\t\u{1F600}\r"])
var sent = presses()
precondition(sent.map { $0.key } == [0, 0, 36, 48, 0, 36])
precondition(sent.map { $0.text } == ["s", "\u{4E2D}", "", "", "\u{1F600}", ""])
precondition(posted.allSatisfy { $0.event.flags.isEmpty } && created == posted.count)
precondition(Set(result.keys) == ["posted", "frontmost_changed", "pid", "window_id"])
precondition(result["posted"] as? Int == 6 && result["frontmost_changed"] as? Bool == false)
// CRLF is one Return, and a CR before it is another.
reset(); result = done("bg_type", ["text": "a\r\nb\r\r\n"])
precondition(presses().map { $0.key } == [0, 36, 0, 36, 36] && result["posted"] as? Int == 5)
// One visible character can hold any number of code points; they are sent one by one.
let stacked = "e" + String(repeating: "\u{301}", count: 40)
reset(); result = done("bg_type", ["text": stacked])
precondition(stacked.count == 1 && result["posted"] as? Int == 41)
precondition(presses().map { $0.text }.joined().unicodeScalars.elementsEqual(stacked.unicodeScalars))
reset(); onAction = { front = 9001 }
precondition(done("bg_type", ["text": "a"])["frontmost_changed"] as? Bool == true)
// Events are allocated before the first is sent, so a failure leaves no partial text.
for failure in 1...4 { reset(); failAt = failure; rejected("could not create", "bg_type", ["text": "s3cret"]) }

reset(); userHolds = .maskCommand
result = done("bg_key", ["key": 124, "modifiers": ["shift", "alt"]])
precondition(presses().map { $0.key } == [124] && posted[0].event.flags == [.maskShift, .maskAlternate])
precondition(Set(result.keys) == ["posted_key", "modifiers", "frontmost_changed", "pid", "window_id"])
precondition(result["posted_key"] as? Int == 124 && result["modifiers"] as? [String] == ["shift", "alt"])
reset(); userHolds = .maskCommand; result = done("bg_key", ["key": 53])
precondition(posted[0].event.flags.isEmpty && presses()[0].text == "" && result["modifiers"] as? [String] == [])
reset(); failAt = 2; rejected("could not create", "bg_key", ["key": 53])

// Once a key went out, whatever ends the request early is an ordinary error that says how far it got.
// The key is always released, also when pressing it is what changed the focus.
func stopped(after count: Int, _ why: String, line: Int = #line) {
    let reply = send("bg_type", ["text": "s3cret"])
    precondition(reply["ok"] as? Bool == false && reply["error_code"] == nil, "line \(line): \(reply)")
    let message = reply["error"] as! String
    precondition(message.hasPrefix("bg_type stopped after \(count) of 6 key presses: "), "line \(line): \(message)")
    precondition(message.contains(why) && !message.contains("s3cret"), "line \(line): \(message)")
    precondition(presses(line).count == count, "line \(line): \(posted.count) events")
}
for event in [1, 2] {
    reset(); onAction = { if posted.count == event { focused = 101 } }; stopped(after: 1, "focused window")
    reset(); onAction = { if posted.count == event { focused = nil } }; stopped(after: 1, "focused window")
    reset(); onAction = { if posted.count == event { quit() } }; stopped(after: 1, "app quit")
    reset(); onAction = { if posted.count == event { callCost = 3 } }; stopped(after: 1, "focused window")
    reset(); onAction = { if posted.count == event { parked = true } }
    aborted("bg_type", ["text": "s3cret"], after: 2)
}
reset(); onAction = { if posted.count == 8 { focused = 101 } }; stopped(after: 4, "focused window")
// What happens while the app says where its focus is counts for the key that would follow.
func whileAsked(after count: Int, _ change: @escaping () -> Void) {
    reset(); onRead = { if $0 == kAXFocusedWindowAttribute && posted.count == 2 * count { change() } }
}
for count in [0, 1, 3] {
    whileAsked(after: count) { parked = true }; aborted("bg_type", ["text": "s3cret"], after: 2 * count)
}
whileAsked(after: 0) { quit() }; refused("window_gone", "bg_type", ["text": "s3cret"])
whileAsked(after: 0) { advance(8) }; timedOut("bg_type", ["text": "s3cret"])
whileAsked(after: 3) { quit() }; stopped(after: 3, "app quit")
whileAsked(after: 3) { advance(8) }; stopped(after: 3, "did not answer within 8.0 s")
// Two calls find the window and one precedes each key. At 2 s each, the answer for the second key comes
// at 8 s, and the key is not sent.
reset(); callCost = 2; stopped(after: 1, "did not answer within 8.0 s")
precondition(timeouts == [2, 2, 2, 2] && clock - requestStart == 8_000_000_000)

// The longest text goes out whole; a longer one costs nothing.
let longest = String(repeating: "\u{1F600}", count: 2048)
reset(); result = done("bg_type", ["text": longest])
precondition(result["posted"] as? Int == 2048 && posted.count == 4096)
func unsupported(_ method: String, _ extra: [String: Any], line: Int = #line) {
    reset(); refused("unsupported_input", method, extra, line: line)
    precondition(created == 0 && windowReads == 0, "line \(line)")
}
unsupported("bg_type", ["text": longest + "a"])
unsupported("bg_type", ["text": "s3cret" + longest])
unsupported("bg_type", ["text": ""])
// NUL, Backspace, Escape, Delete and a C1 control would act as commands.
for control in ["\u{0}", "\u{8}", "\u{1B}", "\u{7F}", "\u{9B}"] { unsupported("bg_type", ["text": "s3cret" + control]) }
// A modifier key on its own would be a way around the refusal of Command and Control.
for key in 54...63 { unsupported("bg_key", ["key": key]) }
for modifiers in [["cmd"], ["ctrl"], ["shift", "cmd"]] { unsupported("bg_key", ["key": 0, "modifiers": modifiers]) }
for key in [52, 64, 0, 65535] { reset(); _ = done("bg_key", ["key": key, "modifiers": [String]()]) }

// A malformed request is not a background refusal: no other way of sending it would do.
func malformed(_ part: String, _ method: String, _ extra: [String: Any], line: Int = #line) {
    reset(); rejected(part, method, extra, line: line)
    precondition(created == 0 && windowReads == 0, "line \(line)")
}
malformed("text must be a string", "bg_type", [:])
for text: Any in [5, true, NSNull(), ["s3cret"]] { malformed("text must be a string", "bg_type", ["text": text]) }
malformed("key must be an integer", "bg_key", [:])
for key: Any in ["36", 1.5, true, -1, 65536, NSNull()] { malformed("key must be an integer", "bg_key", ["key": key]) }
for modifiers: Any in [["shift", "shift"], "shift", [1], ["cmd", 1], NSNull()] {
    malformed("modifiers must be a list", "bg_key", ["key": 0, "modifiers": modifiers])
}
malformed("unknown modifier: super", "bg_key", ["key": 0, "modifiers": ["super"]])
malformed("unknown modifier: super", "bg_key", ["key": 0, "modifiers": ["cmd", "super"]])
malformed("key must be an integer", "bg_key", ["key": "55", "modifiers": ["cmd"]])
for (method, input) in [("bg_type", ["text": "s3cret"]), ("bg_key", ["key": 0])] as [(String, [String: Any])] {
    reset(); windowRows = []; refused("window_gone", method, input)
    reset(); axWindows = []; refused("window_ambiguous", method, input)
    reset(); focused = nil; refused("not_focused_window", method, input)
    reset(); focused = 101; refused("not_focused_window", method, input)
    reset(); addWindows(3); callCost = 1.5; timedOut(method, input)
    precondition(timeouts == [2, 2, 2, 2, 2, 0.5])
    // Another window that takes the place of this one right after the first look has the focus as well.
    reset(); onWindowRead = replaceWindow; refused("window_gone", method, input)
    reset(); onWindowRead = { replaceWindow(); windowRows.append(row(42, home)) }
    refused("window_ambiguous", method, input)
    reset(); onRefresh = { if windowReads == 1 { place(home.offsetBy(dx: 0, dy: 1)) } }
    refused("window_changed", method, input)
    // The last look comes after the app list was brought up to date, right before the first key.
    reset(); onRefresh = { if windowReads == 1 { focused = 101 } }; refused("not_focused_window", method, input)
    reset(); onRefresh = { if windowReads == 1 { quit() } }; refused("window_gone", method, input)
    reset(); onRefresh = { if windowReads == 1 { parked = true } }; aborted(method, input); untouched(#line)
    reset(bundle: "electron"); refused("unsupported_app", method, input); precondition(enabled == 0)
    // An app that cannot be identified is not taken for a native one.
    for bundle in ["catalyst", "unreadable", "missing", nil] {
        reset(bundle: bundle); refused("unsupported_app", method, input)
    }
    reset(); mayPost = false; rejected("does not let this helper post events", method, input)
    reset(); rejected("unknown field: x", method, input.merging(["x": 1]) { $1 })
}
// The Info.plist is the one on disk now, also for an app that was replaced since it was last asked for.
let bundles = URL(fileURLWithPath: CommandLine.arguments[1])
let updated = bundles.appendingPathComponent("updated/Contents/Info.plist")
reset(bundle: "updated"); _ = done("bg_key", ["key": 0])
try! Data(contentsOf: bundles.appendingPathComponent("catalyst/Contents/Info.plist")).write(to: updated)
reset(bundle: "updated"); refused("unsupported_app", "bg_key", ["key": 0])
print("passed")
"""

_DISPATCH_CHECKS = r"""
let requests: [(String, [String: Any])] = [("bg_click", point), ("bg_type", ["text": "a"]), ("bg_key", ["key": 0])]
for (method, input) in requests {
    reset(); parked = true; aborted(method, input); untouched(#line)
    reset(); trusted = false
    let ungranted = send(method, input)
    precondition(ungranted["ok"] as? Bool == false && ungranted["error"] as? String == axGrantError, method)
    untouched(#line)
    reset(); _ = done(method, input)
}
let ping = dispatch(["id": 1, "method": "ping"])["result"] as! [String: Any]
precondition(ping["bg_input_v1"] as? Bool == true)
print("passed")
"""


# meiva:note
# The real `BackgroundInput.swift`, `Accessibility.swift` and `dispatch` over the inert desktop.
def _program(checks: str) -> str:
    desktop = helper_source("Desktop.swift")
    sources = "\n".join(
        [
            request_fields(),
            between(desktop, "func selectedRunningApp(", "func listApps("),
            between(
                helper_source("Input.swift"), "func inputModifiers(", "/// A mouse button by name"
            ),
            between(
                helper_source("Indicator.swift"),
                "/// A window the next input lands on",
                "/// The window the input request",
            ),
            helper_source("Accessibility.swift"),
            dispatch_body(),
            between(_SOURCE, "/// How long one request"),
        ]
    ).replace("import AppKit\n", "")
    called = set(re.findall(r"\b(AXUIElement\w+)\s*\(", sources))
    assert called - {"AXUIElementGetTypeID"} <= _INERT.keys(), called
    for name, inert in _INERT.items():
        sources = re.sub(rf"\b{name}\b", inert, sources)
    stubs = dispatch_stubs(
        [
            "requestGrants",
            "listWindows",
            "focusApp",
            "screencaptureWindow",
            "screencaptureRegion",
            "click",
            "drag",
            "typeText",
            "key",
            "scroll",
            "mouseMove",
            "mouseDown",
            "mouseUp",
            "mouseReleaseAll",
            "clipboardRead",
            "clipboardWrite",
            "indicatorStop",
            "windowInfo",
            "screenSize",
            "spawnProcess",
            "sessionList",
            "sessionHas",
            "signalSession",
        ]
    )
    return _HARNESS + stubs + sources + _CHECKS + checks


# meiva:note
# App bundles as `axFrameworkHint` and the Info.plist check read them from disk.
def _bundles(root: Path) -> None:
    (root / "electron/Contents/Frameworks/Electron Framework.framework").mkdir(parents=True)
    native = plistlib.dumps({"CFBundleIdentifier": "test.app"})
    catalyst = plistlib.dumps({"CFBundleIdentifier": "test.app", "UIDeviceFamily": [6]})
    for name, info in (
        ("native", native),
        ("updated", native),
        ("electron", native),
        ("catalyst", catalyst),
        ("unreadable", b"not a property list"),
    ):
        contents = root / name / "Contents"
        contents.mkdir(parents=True, exist_ok=True)
        _ = (contents / "Info.plist").write_bytes(info)


@pytest.mark.requires_host("darwin")
@pytest.mark.parametrize(
    "checks",
    [
        pytest.param(_CLICK_CHECKS, id="click"),
        pytest.param(_KEYBOARD_CHECKS, id="keyboard"),
        pytest.param(_DISPATCH_CHECKS, id="dispatch"),
    ],
)
def test_background_input_contract(tmp_path: Path, checks: str) -> None:
    _bundles(tmp_path)
    program = tmp_path / "background.swift"
    _ = program.write_text(_program(checks))
    result = run_bounded(
        ["swift", str(program), str(tmp_path)], timeout=90, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "passed"


# meiva:note
# The helper is the one holder of the desktop grants, so its background path may use documented API
# only, and none of the calls that move the pointer or bring an app forward.
def test_background_source_uses_public_background_api_only() -> None:
    for forbidden in (
        "cghidEventTap",
        "activate",
        "CGWarpMouseCursorPosition",
        "SLEventPostToPid",
        "CGEventSetWindowLocation",
        "SLPSPostEventRecordTo",
        "dlsym",
        "SkyLight",
        "post(tap",
        "postInputEvent",
        "IntegerValueField",
        "CGEventField",
    ):
        assert forbidden not in _SOURCE, forbidden
    called = set(re.findall(r"\b((?:AXUIElement|CG|CGS|SL|NS)[A-Z]\w*)\s*[(.]", _SOURCE))
    assert called == {
        "AXUIElementCopyActionNames",
        "AXUIElementCopyAttributeValue",
        "AXUIElementCopyElementAtPosition",
        "AXUIElementCreateApplication",
        "AXUIElementGetTypeID",
        "AXUIElementPerformAction",
        "AXUIElementSetMessagingTimeout",
        "CGEvent",
        "CGKeyCode",
        "CGPoint",
        "CGPreflightPostEventAccess",
        "NSDictionary",
        "NSWorkspace",
    }


def test_dispatch_gates_background_input_and_leaves_its_badge_to_the_target() -> None:
    server = helper_source("Server.swift")

    def methods(name: str) -> set[str]:
        return set(re.findall(r'"(\w+)"', between(server, f"let {name}: Set<String> = [", "]")))

    background = {"bg_click", "bg_type", "bg_key"}
    assert background <= methods("cornerFailsafeMethods")
    assert background <= methods("axGatedMethods")
    assert not background & methods("indicatorInputMethods")
    assert '"bg_input_v1": true' in between(server, 'case "ping":', 'case "request_grants":')
