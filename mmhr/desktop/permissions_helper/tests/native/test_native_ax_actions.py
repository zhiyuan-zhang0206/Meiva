from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import pytest

from base.host.proc import run_bounded

from ..support import between, helper_source, request_fields


# meiva:note
# The accessibility walk and actions, with `more` slices of the same file, over inert elements.
def ax_program(*more: str) -> str:
    source = helper_source("Accessibility.swift")
    actual = "\n".join(
        [
            request_fields(),
            between(helper_source("Desktop.swift"), "func selectedRunningApp(", "func listApps("),
            between(source, "private let axTreeAttributes:", "private let axVisibleChildrenRoles:"),
            between(source, "private let axVisibleChildrenRoles:", "private let axMaxStringLength"),
            between(
                source, "private let axMaxStringLength =", "private let axTreeFrameworkMarkers:"
            ),
            between(source, "private var axEnabledPids:", "private func fnv1a("),
            between(source, "private func fnv1a(", "func axFrameworkHint("),
            between(source, "private func axPickWindow(", "// NSString ranges"),
            between(source, "private func axSelectionRange("),
            *more,
        ]
    )
    replacements = {
        "AXUIElementGetPid": "inertGetPid",
        "AXUIElementSetMessagingTimeout": "inertTimeout",
        "AXUIElementCreateApplication": "inertApplication",
        "AXUIElementCopyAttributeValue": "inertAttribute",
        "AXUIElementCopyMultipleAttributeValues": "inertBatch",
        "AXUIElementCopyActionNames": "inertActions",
        "AXUIElementPerformAction": "inertPerform",
        "AXUIElementIsAttributeSettable": "inertSettable",
        "AXUIElementSetAttributeValue": "inertSetAttribute",
    }
    calls = set(re.findall(r"\b(AXUIElement\w+)\s*\(", actual))
    assert calls <= replacements.keys() | {"AXUIElementGetTypeID"}, calls
    for name, replacement in replacements.items():
        actual = re.sub(rf"\b{name}\b", replacement, actual)
    harness = r"""
import Foundation
import CoreFoundation
import CoreGraphics
import ApplicationServices
enum OpError: Error { case bad(String) }
final class NSRunningApplication {
    let localizedName: String?
    let bundleIdentifier: String?
    let processIdentifier: pid_t
    var isTerminated = false
    init(localizedName: String?, bundleIdentifier: String?, processIdentifier: pid_t) {
        self.localizedName = localizedName
        self.bundleIdentifier = bundleIdentifier
        self.processIdentifier = processIdentifier
    }
}
class NSWorkspace {
    static let shared = NSWorkspace()
    var runningApplications = [NSRunningApplication(localizedName: "Editor",
        bundleIdentifier: "test.editor", processIdentifier: 9001)]
}
func refreshAppKit() { }
// Creating these refs performs no accessibility reads or writes.
let appRef = AXUIElementCreateApplication(9001)
let windowRef = AXUIElementCreateApplication(9002)
let elementRef = AXUIElementCreateApplication(9003)
let otherWindow = AXUIElementCreateApplication(9004)
let otherAppRef = AXUIElementCreateApplication(8001)
var windows = [windowRef]
var elementWindow: AXUIElement? = windowRef
var freshValues: [AnyObject] = []
var offered = [String]()
var canSetRange = true
var pidValue: pid_t = 9001
var mutationStatus = AXError.success
var mutations = [String]()
var selectedRange: CFRange?
var batchReads = 0
var elementWindowReads = 0
func axFrameworkHint(_ app: NSRunningApplication) -> String { "" }
/// Each capture-badge request: the pid, and how many mutations had run by then.
var axHolds: [(pid: Int, mutationsBefore: Int)] = []
func holdIndicator(axWindowFrame frame: CGRect?, pid: Int) { axHolds.append((pid, mutations.count)) }
func axEnableChromiumAccessibility(_ axApp: AXUIElement, app: NSRunningApplication,
                                   bound: (AXUIElement) -> Void) -> String {
    preconditionFailure("the native test does not enable Chromium")
}
func inertApplication(_ pid: pid_t) -> AXUIElement {
    precondition(pid == 9001 || pid == 8001)
    return pid == 9001 ? appRef : otherAppRef
}
func inertGetPid(_ element: AXUIElement, _ pid: inout pid_t) -> AXError {
    pid = pidValue
    return .success
}
/// macOS keeps a timeout on the reference it was set on, not on the element behind it.
var bounded: [AXUIElement] = []
/// Each question that would have waited for the system default instead.
var unbounded: [String] = []
func asked(_ element: AXUIElement, _ question: String) {
    if !bounded.contains(where: { $0 === element }) { unbounded.append(question) }
}
func inertTimeout(_ element: AXUIElement, _ timeout: Float) -> AXError {
    bounded.append(element)
    return .success
}
var focusedWindow: CFTypeRef?
func inertAttribute(_ element: AXUIElement, _ attribute: CFString,
                    _ result: inout CFTypeRef?) -> AXError {
    asked(element, attribute as String)
    if (CFEqual(element, appRef) || CFEqual(element, otherAppRef)) && attribute as String == kAXWindowsAttribute {
        result = windows as CFArray
        return .success
    }
    if attribute as String == kAXWindowAttribute {
        elementWindowReads += 1
        guard let window = elementWindow else { return .noValue }
        result = window
        return .success
    }
    if attribute as String == kAXFocusedWindowAttribute, let window = focusedWindow {
        result = window
        return .success
    }
    if attribute as String == kAXFocusedWindowAttribute || attribute as String == kAXMainWindowAttribute {
        return .noValue
    }
    if let index = [kAXPositionAttribute, kAXSizeAttribute].firstIndex(of: attribute as String) {
        guard !(freshValues[6 + index] is NSNull) else { return .noValue }
        result = freshValues[6 + index]
        return .success
    }
    preconditionFailure("unexpected attribute query")
}
func inertBatch(_ element: AXUIElement, _ attributes: CFArray,
                _ options: AXCopyMultipleAttributeOptions, _ result: inout CFArray?) -> AXError {
    asked(element, "attributes")
    batchReads += 1
    result = ((attributes as! [String]) == [kAXPositionAttribute, kAXSizeAttribute]
        ? Array(freshValues[6...7]) : freshValues) as CFArray
    return .success
}
func inertActions(_ element: AXUIElement, _ result: inout CFArray?) -> AXError {
    asked(element, "actions")
    result = offered as CFArray
    return .success
}
func inertPerform(_ element: AXUIElement, _ action: CFString) -> AXError {
    mutations.append("action:" + (action as String))
    return mutationStatus
}
func inertSettable(_ element: AXUIElement, _ attribute: CFString,
                   _ settable: inout DarwinBoolean) -> AXError {
    settable = DarwinBoolean(canSetRange)
    return .success
}
func inertSetAttribute(_ element: AXUIElement, _ attribute: CFString,
                       _ value: CFTypeRef) -> AXError {
    mutations.append("attribute:" + (attribute as String))
    if attribute as String == kAXSelectedTextRangeAttribute {
        precondition(CFGetTypeID(value) == AXValueGetTypeID())
        var range = CFRange()
        precondition(AXValueGetValue(value as! AXValue, .cfRange, &range))
        selectedRange = range
    }
    return mutationStatus
}
func reset() {
    windows = [windowRef]; elementWindow = windowRef
    offered = []; canSetRange = true; pidValue = 9001
    mutationStatus = .success; mutations = []; selectedRange = nil
    batchReads = 0; elementWindowReads = 0; axHolds = []
    bounded = []; unbounded = []; focusedWindow = nil
    freshValues = ["AXTextField" as NSString, "AXSearchField" as NSString,
                   "Editor" as NSString, NSNull(), "text" as NSString,
                   "field-id" as NSString, NSNull(), NSNull(), NSNull(), NSNull(),
                   NSNull(), NSNull(), NSNull()]
    install()
}
func install(_ element: AXUIElement = elementRef) {
    let values: [AnyObject?] = freshValues.map { $0 }
    axElementTables[9001] = [7: AXEntry(element: element, sig: axSignature(role: axString(values[0]),
        values: values), window: windowRef)]
}
func request(_ action: String, _ extra: [String: Any] = [:]) -> [String: Any] {
    var result: [String: Any] = ["app": "Editor", "pid": 9001, "id": 7, "action": action]
    result.merge(extra) { $1 }
    return result
}
func stale(_ action: String, _ extra: [String: Any] = [:]) throws {
    let result = try axAct(request(action, extra))
    precondition(mutations.isEmpty, "stale target was mutated")
    precondition(axHolds.isEmpty, "stale target was marked")
    precondition(result["stale"] as? Bool == true && result["completed"] as? Bool == false)
}
func refused(_ action: String, _ extra: [String: Any] = [:], containing: String) {
    do { _ = try axAct(request(action, extra)); preconditionFailure("expected refusal") }
    catch OpError.bad(let message) {
        precondition(message.contains(containing))
        precondition(!message.contains("private-context"))
    } catch { preconditionFailure("unexpected error") }
    precondition(mutations.isEmpty)
}
"""
    return harness + actual


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swift") is None, reason="needs Swift on macOS"
)
def test_native_ax_actions_window_identity_selection_and_reported_actions(tmp_path: Path) -> None:
    checks = r"""
precondition(CFEqual(windowRef, windowRef) && !CFEqual(windowRef, otherWindow))
let originalApp = NSWorkspace.shared.runningApplications[0]
let sameNameApp = NSRunningApplication(localizedName: "Editor",
    bundleIdentifier: "test.editor", processIdentifier: 8001)
NSWorkspace.shared.runningApplications = [sameNameApp, originalApp]
for selector: [String: Any] in [["app": "Editor"], ["app": "test.editor"], ["bundle_id": "test.editor"]] {
    do { _ = try axSelectedRunningApp(selector); preconditionFailure("ambiguous selection accepted") }
    catch OpError.bad(let message) { precondition(message.contains("ambiguous")) }
}
let selectedByPID = try axSelectedRunningApp(["pid": 9001])
precondition(selectedByPID.processIdentifier == 9001)
reset(); offered = ["AXPress"]
let pinned = try axAct(request("press"))
precondition(pinned["completed"] as? Bool == true && mutations == ["action:AXPress"])
// The badge is requested for the pinned process, after the stale checks and before the action.
precondition(axHolds.count == 1 && axHolds[0].pid == 9001 && axHolds[0].mutationsBefore == 0)
NSWorkspace.shared.runningApplications = [originalApp, sameNameApp]
reset(); offered = ["AXPress"]
_ = try axAct(request("press"))
precondition(mutations == ["action:AXPress"])
NSWorkspace.shared.runningApplications = [originalApp]
let selectedByBundle = try axSelectedRunningApp(["bundle_id": "test.editor"])
precondition(selectedByBundle.processIdentifier == 9001)
reset()
NSWorkspace.shared.runningApplications = [sameNameApp, originalApp]
do {
    _ = try axTree(["pid": 8001, "scope": 7, "scope_fp": "known"])
    preconditionFailure("scope accepted another PID")
} catch OpError.bad(let message) { precondition(message.contains("does not belong")) }
precondition(batchReads == 0 && mutations.isEmpty)
NSWorkspace.shared.runningApplications = [sameNameApp]
do {
    _ = try axTree(["bundle_id": "test.editor", "scope": 7, "scope_fp": "known"])
    preconditionFailure("scope accepted another bundle instance")
} catch OpError.bad(let message) { precondition(message.contains("does not belong")) }
precondition(batchReads == 0 && mutations.isEmpty)
NSWorkspace.shared.runningApplications = [originalApp]
let scoped = try axTree(["pid": 9001, "scope": 7, "scope_fp": "known"])
precondition(scoped["pid"] as? Int == 9001 && scoped["visited"] as? Int == 1)
reset(); windows = []; offered = ["AXIncrement"]
try stale("perform_action", ["native_action": "AXIncrement"])
precondition(batchReads == 0)
reset(); elementWindow = otherWindow
try stale("select_text", ["text": "text"])
precondition(batchReads == 0)
reset(); elementWindow = nil
try stale("select_text", ["text": "text"])
precondition(batchReads == 0)
reset(); pidValue = 9010; offered = ["AXIncrement"]
try stale("perform_action", ["native_action": "AXIncrement"])
precondition(batchReads == 0)
reset(); freshValues[2] = "Changed editor" as NSString
try stale("select_text", ["text": "text"])
reset(); axElementTables = [:]
try stale("perform_action", ["native_action": "AXIncrement"])
reset(); offered = ["AXCustomApplicationAction"]
let performed = try axAct(request("perform_action", ["native_action": "AXCustomApplicationAction"]))
precondition(performed["completed"] as? Bool == true)
precondition(mutations == ["action:AXCustomApplicationAction"])
reset(); refused("unknown", containing: "unknown ax_act action")
reset(); offered = ["AXDecrement"]
refused("perform_action", ["native_action": "AXIncrement"], containing: "does not offer")
reset(); freshValues[1] = "AXSecureTextField" as NSString
refused("select_text", ["text": "text"], containing: "secure")
reset(); canSetRange = false
refused("select_text", ["text": "text"], containing: "not settable")
reset(); freshValues[4] = NSNumber(value: 42)
refused("select_text", ["text": "42"], containing: "no string")
reset()
freshValues[4] = (String(repeating: "x", count: 500) + "\u{1F600}before \u{1F984} after") as NSString
let selected = try axAct(request("select_text", ["text": "\u{1F984}", "prefix": "before ", "suffix": " after"]))
precondition(selected["completed"] as? Bool == true)
precondition(selectedRange?.location == 509 && selectedRange?.length == 2)
precondition(mutations == ["attribute:AXSelectedTextRange"])
let encoded = String(data: try JSONSerialization.data(withJSONObject: selected), encoding: .utf8)!
precondition(selected["text"] == nil && selected["prefix"] == nil && selected["suffix"] == nil)
precondition(!encoded.contains("before ") && !encoded.contains(" after"))
reset(); freshValues[4] = "text text" as NSString
refused("select_text", ["text": "text", "prefix": "private-context"], containing: "no exact match")
reset(); offered = ["AXCustomApplicationAction"]; mutationStatus = .cannotComplete
let unanswered = try axAct(request("perform_action", ["native_action": "AXCustomApplicationAction"]))
precondition(unanswered["completed"] as? Bool == false && unanswered["unanswered"] as? Bool == true)
precondition(mutations == ["action:AXCustomApplicationAction"])
reset(); freshValues[0] = "AXWindow" as NSString; install(windowRef)
elementWindow = nil; offered = ["AXRaise"]
let raised = try axAct(request("perform_action", ["native_action": "AXRaise"]))
precondition(raised["completed"] as? Bool == true && mutations == ["action:AXRaise"])
precondition(elementWindowReads == 0)
print("native AX action contract passed")
"""
    program = tmp_path / "actions.swift"
    program.write_text(ax_program() + checks)
    result = run_bounded(["swift", str(program)], timeout=60, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "native AX action contract passed"
