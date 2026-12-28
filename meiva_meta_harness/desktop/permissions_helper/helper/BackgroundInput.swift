// Input for one window that stays where it is: a press through accessibility, and keystrokes sent
// to the process that owns the window. Public API only. Nothing here moves the pointer, reorders
// windows or brings an app forward, and nothing here falls back to the input that does.

import AppKit

/// A background action refused before anything was performed or posted, so the caller can safely
/// choose another way. `dispatch` tags the reply `error_code: "background_refused"`. A malformed
/// request, a request that ran out of time and an action that was attempted and failed are each an
/// `OpError`, never this.
struct BackgroundRefused: Error {
    let reason: String
    let hint: String
}

/// How long one request may take. The client gives up on a reply after 30 s, and the helper must not
/// act for a caller that is gone.
private let backgroundBudgetSeconds = 8.0

/// Longest wait for one accessibility answer within that budget.
private let backgroundMessagingSeconds = 2.0

/// How far above the element under the point a pressable one is looked for.
private let backgroundAncestorLimit = 8

/// Longest text of one request, in Unicode code points. Each key press waits for the app to say which
/// window has its focus; at 3 ms for that, the longest text takes 6 s of the budget.
private let backgroundTextLimit = 2048

/// The one deadline every accessibility call of a request shares, on the monotonic clock.
private struct BackgroundDeadline {
    private let end = DispatchTime.now().uptimeNanoseconds + UInt64(backgroundBudgetSeconds * 1_000_000_000)

    /// The seconds that are left. The last 5 ms do not count: Mach messages time out in whole
    /// milliseconds, so a call that the deadline cut short may return just before it.
    @discardableResult func check() throws -> Double {
        let now = DispatchTime.now().uptimeNanoseconds
        guard now + 5_000_000 < end
        else { throw OpError.bad("the app did not answer within \(backgroundBudgetSeconds) s") }
        return Double(end - now) / 1_000_000_000
    }

    /// Limit the next accessibility call on `element` to the time that is left. Needed before each
    /// call: the limit belongs to one element, and the time left shrinks.
    func bound(_ element: AXUIElement) throws {
        AXUIElementSetMessagingTimeout(element, Float(min(backgroundMessagingSeconds, try check())))
    }

    /// Make one accessibility query on `element`. When it used up the time, its result says nothing about
    /// the app and is not looked at.
    func ask<Answer>(_ element: AXUIElement, _ query: () -> Answer) throws -> Answer {
        try bound(element)
        let answer = query()
        try check()
        return answer
    }
}

// MARK: - Target window

private func requestedWindow(_ req: [String: Any]) throws -> IndicatorWindow {
    IndicatorWindow(pid: try inputInteger(req, "pid", lower: 1, upper: Int(Int32.max)),
                    windowID: try inputInteger(req, "window_id", lower: 1, upper: Int(UInt32.max)))
}

private func windowGone() -> BackgroundRefused {
    BackgroundRefused(reason: "window_gone", hint: "the window is closed, minimized or on another Space, or its "
        + "app quit; call list_windows again")
}

private func windowMoved() -> BackgroundRefused {
    BackgroundRefused(reason: "window_changed", hint: "the window moved or was resized during the request; try again")
}

private func windowAmbiguous() -> BackgroundRefused {
    BackgroundRefused(reason: "window_ambiguous", hint: "the window cannot be matched to exactly one "
        + "accessibility window; use ax_tree and ax_act instead")
}

private func owningApp(_ id: IndicatorWindow) throws -> NSRunningApplication {
    guard let app = try? selectedRunningApp(["pid": id.pid]) else { throw windowGone() }
    return app
}

/// One look at the window list: the requested window's bounds, and every window they were seen with.
private struct WindowSighting {
    let id: IndicatorWindow
    let bounds: CGRect
    private let all: [OnScreenWindow]

    init(of id: IndicatorWindow) throws {
        self.id = id
        all = onScreenWindows()
        guard let live = all.first(where: { $0.pid == id.pid && $0.id == id.windowID && $0.layer == 0 })
        else { throw windowGone() }
        bounds = live.bounds
    }

    /// Whether this window, and no other normal window of its app, has the accessibility frame `frame`.
    func isOnlyWindow(at frame: CGRect) -> Bool {
        all.filter { $0.pid == id.pid && $0.layer == 0 && sameWindowFrame($0.bounds, frame) }
            .map { $0.id } == [id.windowID]
    }
}

/// The window an action is for: its bounds (logical points, top-left origin) and the accessibility
/// element that stands for it, with the frame that element had when the two were matched.
private struct BackgroundWindow {
    let id: IndicatorWindow
    let app: NSRunningApplication
    let axApp: AXUIElement
    let window: AXUIElement
    let bounds: CGRect
    let frame: CGRect
    let deadline: BackgroundDeadline
}

/// Find the accessibility element of a sighted window. Public API has no direct mapping between the
/// two, so they are matched by frame, both ways within one sighting: one accessibility window has the
/// window's frame, and no other window of the app has that element's frame. `unavailable` is the refusal
/// for an app that shows no accessibility windows at all, when there is a better one than ambiguity.
private func backgroundWindow(_ app: NSRunningApplication, _ sighting: WindowSighting, _ deadline: BackgroundDeadline,
                              unavailable: BackgroundRefused? = nil) throws -> BackgroundWindow {
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    var windows: CFTypeRef?
    _ = try deadline.ask(axApp) {
        AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &windows)
    }
    let elements = axElements(windows)
    if elements.isEmpty, let unavailable = unavailable { throw unavailable }
    var matches: [(window: AXUIElement, frame: CGRect)] = []
    for window in elements {
        if let frame = try deadline.ask(window, { axWindowFrame(window) }), sameWindowFrame(sighting.bounds, frame) {
            matches.append((window, frame))
        }
    }
    guard matches.count == 1, let match = matches.first, sighting.isOnlyWindow(at: match.frame)
    else { throw windowAmbiguous() }
    return BackgroundWindow(id: sighting.id, app: app, axApp: axApp, window: match.window, bounds: sighting.bounds,
                            frame: match.frame, deadline: deadline)
}

/// The requested window may have closed right after it was sighted, and another one of the app opened in
/// its place and been matched instead. Seeing it once more, where it was and alone there, rules that out.
private func requireStillThere(_ target: BackgroundWindow) throws {
    let now = try WindowSighting(of: target.id)
    guard now.bounds == target.bounds else { throw windowMoved() }
    guard now.isOnlyWindow(at: target.frame) else { throw windowAmbiguous() }
}

/// An app can take seconds to answer, in which the user may stop Meiva or the app may quit. So this comes
/// after the last query before an action.
private func requireNotStopped(_ target: BackgroundWindow) throws {
    try cornerFailsafe()
    guard !target.app.isTerminated else { throw windowGone() }
}

/// Run `action` with the capture badge on the target window, once the window was seen again and `check`
/// has passed as the last step before it. The result says whether a different app is in front right after
/// the action: an app may bring itself forward when it handles one, and nothing here can prevent that.
/// AppKit is refreshed first both times, or it would answer from its cache.
private func actInBackground(_ target: BackgroundWindow, check: () throws -> Void,
                             action: () throws -> Void) throws -> [String: Any] {
    refreshAppKit()
    try requireStillThere(target)
    try check()
    let before = NSWorkspace.shared.frontmostApplication?.processIdentifier
    captureIndicator.hold(target.id, seconds: indicatorHoldSeconds)
    try action()
    refreshAppKit()
    let after = NSWorkspace.shared.frontmostApplication?.processIdentifier
    return ["frontmost_changed": after != before, "pid": target.id.pid, "window_id": target.id.windowID]
}

// MARK: - Click

/// The size the caller last saw the window at, when it gives one.
private struct ExpectedSize {
    let width: Double
    let height: Double
    let tolerance: Double

    init?(_ req: [String: Any]) throws {
        guard ["expected_width", "expected_height", "size_tolerance"].contains(where: { req[$0] != nil })
        else { return nil }
        width = try inputNumber(req, "expected_width")
        height = try inputNumber(req, "expected_height")
        tolerance = try inputNumber(req, "size_tolerance", defaultValue: 1)
        guard tolerance >= 0 else { throw OpError.bad("size_tolerance must not be negative") }
    }
}

/// Refuse a window whose size is not the one the caller saw, or that `point` is outside of. Its
/// position is not compared: a window that only moved is still the window the caller means.
private func requireAsSeen(_ size: CGSize, _ expected: ExpectedSize?, holding point: CGPoint) throws {
    if let expected = expected, abs(size.width - expected.width) > expected.tolerance
        || abs(size.height - expected.height) > expected.tolerance {
        throw BackgroundRefused(reason: "window_changed", hint: "the window is now \(size.width) x \(size.height) "
            + "points, not \(expected.width) x \(expected.height); take a new snapshot of it")
    }
    guard point.x >= 0, point.y >= 0, point.x < size.width, point.y < size.height else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "the point is outside the window, which is "
            + "\(size.width) x \(size.height) points")
    }
}

/// The actions an element offers. An element without any is ordinary; an unreadable one is an error,
/// because the search would otherwise go on to press what is around it.
private func offeredActions(_ element: AXUIElement, _ deadline: BackgroundDeadline) throws -> [String] {
    var names: CFArray?
    let status = try deadline.ask(element) { AXUIElementCopyActionNames(element, &names) }
    switch status {
    case .success: return names as? [String] ?? []
    case .attributeUnsupported, .noValue: return []
    default: throw OpError.bad("bg_click could not read the actions at this point: AXError \(status.rawValue)")
    }
}

/// The element a press at `hit` means: `hit` itself or its nearest ancestor that offers a press. Each
/// one passed must belong to the target window itself, not to another window or a sheet on it, and the
/// first disabled one ends the search. The window is never pressed. A sheet names the window it is on as
/// its own and need not have a top-level element, so it is also told by its role.
private func pressable(from hit: AXUIElement, in target: BackgroundWindow) throws
    -> (element: AXUIElement, role: String?, label: String?) {
    let attributes = [kAXRoleAttribute, kAXTitleAttribute, kAXDescriptionAttribute, kAXEnabledAttribute,
                      kAXParentAttribute, kAXWindowAttribute, kAXTopLevelUIElementAttribute]
    var next: AXUIElement? = hit
    for _ in 0...backgroundAncestorLimit {
        guard let element = next, !CFEqual(element, target.window) else { break }
        guard let values = try target.deadline.ask(element, { axBatch(element, attributes) })
        else { throw OpError.bad("bg_click could not read the element at this point") }
        guard let owner = values[5], CFEqual(owner, target.window), axString(values[0]) != kAXSheetRole,
              values[6].map({ CFEqual($0, target.window) }) ?? true
        else {
            throw BackgroundRefused(reason: "covered_by_same_app", hint: "another window, sheet or menu of the "
                + "same app is in front at this point; deal with that one first")
        }
        guard axFlag(values[3]) != false else {
            throw BackgroundRefused(reason: "element_disabled", hint: "the control at this point is disabled")
        }
        if try offeredActions(element, target.deadline).contains(kAXPressAction) {
            return (element, axString(values[0]), axString(values[1]) ?? axString(values[2]))
        }
        next = values[4].flatMap { CFGetTypeID($0) == AXUIElementGetTypeID() ? ($0 as! AXUIElement) : nil }
    }
    throw BackgroundRefused(reason: "no_press_action", hint: "nothing at this point can be pressed; for a text "
        + "field use ax_act set_value")
}

/// `bg_click`: press the control at window point `x`/`y` (logical points from the window's top-left
/// corner) without moving the pointer or changing focus. `expected_width`, `expected_height` and
/// `size_tolerance` refuse a window that was resized since the caller looked at it. The reply names
/// what was pressed. As in `ax_act`, `unanswered` means the app did not answer in time and the
/// press may still have run.
func bgClick(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["pid", "window_id", "x", "y", "expected_width", "expected_height",
                                           "size_tolerance"])
    let id = try requestedWindow(req)
    let point = CGPoint(x: try inputNumber(req, "x"), y: try inputNumber(req, "y"))
    let expected = try ExpectedSize(req)
    let deadline = BackgroundDeadline()
    let app = try owningApp(id)
    var sighting = try WindowSighting(of: id)
    try requireAsSeen(sighting.bounds.size, expected, holding: point)
    // Chrome does not know the switch and shows its accessibility tree without it. So an app that refuses
    // the switch is refused only where its tree turns out to be missing.
    var unavailable: BackgroundRefused?
    if !axFrameworkHint(app).isEmpty {
        // Forgets the switch of an app that quit, whose PID this one may have.
        pruneAXTables()
        switch try axEnableChromiumAccessibility(AXUIElementCreateApplication(app.processIdentifier),
                                                 app: app, bound: deadline.bound) {
        case "failed":
            unavailable = BackgroundRefused(reason: "ax_unavailable", hint: "the app shows no accessibility tree "
                + "and refused to turn it on; call focus_app, then click normally")
        case "set":
            // Waiting for the app's tree can outlast a move or a resize.
            sighting = try WindowSighting(of: id)
            try requireAsSeen(sighting.bounds.size, expected, holding: point)
        default: break
        }
    }
    let target = try backgroundWindow(app, sighting, deadline, unavailable: unavailable)
    var found: AXUIElement?
    let hitStatus = try deadline.ask(target.axApp) {
        AXUIElementCopyElementAtPosition(target.axApp, Float(target.bounds.minX + point.x),
                                         Float(target.bounds.minY + point.y), &found)
    }
    guard hitStatus == .success, let hit = found else {
        throw unavailable ?? BackgroundRefused(reason: "no_press_action", hint: "the app gave no element at this "
            + "point (AXError \(hitStatus.rawValue))")
    }
    // Nothing inside the window answers for the point.
    if let unavailable = unavailable, CFEqual(hit, target.window) { throw unavailable }
    let control = try pressable(from: hit, in: target)
    var status = AXError.success
    var result = try actInBackground(target, check: {
        let frame = try deadline.ask(target.window) { axWindowFrame(target.window) }
        try requireNotStopped(target)
        // The control was looked up at a screen position, which is the point only while the window is here.
        guard frame == target.frame else { throw windowMoved() }
        try deadline.bound(control.element)
    }, action: {
        status = AXUIElementPerformAction(control.element, kAXPressAction as CFString)
    })
    guard status == .success || status == .cannotComplete
    else { throw OpError.bad("bg_click press failed: AXError \(status.rawValue)") }
    result["pressed"] = status == .success
    if status == .cannotComplete { result["unanswered"] = true }
    if let role = control.role { result["role"] = role }
    if let label = control.label { result["label"] = String(label.prefix(80)) }
    return result
}

// MARK: - Keyboard

/// Virtual keycodes of the modifier keys themselves (Command through Fn).
private let modifierKeyCodes = 54...63

/// The down and up events of one key.
private typealias KeyPress = (down: CGEvent, up: CGEvent)

/// The window keystrokes may be sent to. Only native AppKit apps take them while in the background.
/// Mac Catalyst apps are told apart by the UIKit device families their Info.plist declares; it is read
/// from disk because `Bundle` keeps the one it read first, and an app without a readable one is
/// refused like an unknown kind.
private func backgroundKeyWindow(_ id: IndicatorWindow) throws -> BackgroundWindow {
    guard CGPreflightPostEventAccess() else {
        throw OpError.bad("macOS does not let this helper post events, so nothing was sent; enable "
            + "MeivaPermissionsHelper in System Settings > Privacy & Security > Accessibility")
    }
    let deadline = BackgroundDeadline()
    let app = try owningApp(id)
    let sighting = try WindowSighting(of: id)
    guard let plist = app.bundleURL?.appendingPathComponent("Contents/Info.plist"),
          let info = NSDictionary(contentsOf: plist), info["UIDeviceFamily"] == nil, axFrameworkHint(app).isEmpty
    else {
        throw BackgroundRefused(reason: "unsupported_app", hint: "background keystrokes reach native AppKit apps "
            + "only, not Chromium, Electron, Mac Catalyst or unidentified apps; use ax_act set_value")
    }
    return try backgroundWindow(app, sighting, deadline)
}

/// Throws unless a key sent now goes to the target: a process routes keystrokes to its own focused
/// window. Between AppKit refreshes, an app that quit shows up as one whose focus cannot be read.
private func requireKeyWindow(_ target: BackgroundWindow) throws {
    var focused: CFTypeRef?
    let status = try target.deadline.ask(target.axApp) {
        AXUIElementCopyAttributeValue(target.axApp, kAXFocusedWindowAttribute as CFString, &focused)
    }
    try requireNotStopped(target)
    guard status == .success, let focused = focused, CFEqual(focused, target.window) else {
        throw BackgroundRefused(reason: "not_focused_window", hint: "the window is not confirmed as its app's "
            + "focused window; use ax_act set_value, or call focus_app first")
    }
}

/// The flags are set even when there are none: a new event may carry the modifiers the user is holding
/// for the app in front.
private func keyPress(_ code: Int, flags: CGEventFlags = [], units: [UInt16] = []) throws -> KeyPress {
    func event(down: Bool) throws -> CGEvent {
        guard let event = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(code), keyDown: down)
        else { throw OpError.bad("could not create key event") }
        event.flags = flags
        if !units.isEmpty { event.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units) }
        return event
    }
    return (try event(down: true), try event(down: false))
}

/// Send `presses`, all allocated beforehand, and look before each one whether it still goes to the
/// target: any key may close the window, move the focus or quit the app. A key is delivered some time
/// after it was sent, so this narrows the gap and cannot close it. Once a key was sent, stopping is an
/// ordinary error that says how far it got.
private func post(_ presses: [KeyPress], to target: BackgroundWindow, for method: String) throws -> [String: Any] {
    try actInBackground(target, check: { try requireKeyWindow(target) }, action: {
        for (sent, press) in presses.enumerated() {
            func stopped(_ why: String) -> OpError {
                .bad("\(method) stopped after \(sent) of \(presses.count) key presses: \(why)")
            }
            if sent > 0 {
                do { try requireKeyWindow(target) }
                catch let lost as BackgroundRefused { throw stopped(lost.hint) }
                catch OpError.bad(let message) { throw stopped(message) }
            }
            for event in [press.down, press.up] {
                event.timestamp = DispatchTime.now().uptimeNanoseconds
                event.postToPid(target.app.processIdentifier)
            }
        }
    })
}

/// `bg_type`: send `text` to the window as one key press per Unicode code point, so that delivery
/// never depends on how much text one event may carry. A line break (CRLF counts as one) and a tab
/// are the real Return and Tab keys; any other control character would act as a command and is
/// refused. The reply says `posted`, not typed: macOS gives no receipt. No error here carries the
/// text, which may be a secret.
func bgType(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["pid", "window_id", "text"])
    let id = try requestedWindow(req)
    guard let text = req["text"] as? String else { throw OpError.bad("text must be a string") }
    guard !text.isEmpty, text.unicodeScalars.count <= backgroundTextLimit else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "text must have 1 to \(backgroundTextLimit) "
            + "code points; send a longer one in parts, or use ax_act set_value")
    }
    guard text.unicodeScalars.allSatisfy({
        $0.properties.generalCategory != .control || ["\n", "\r", "\t"].contains($0)
    }) else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "text must not have control characters other "
            + "than line breaks and tabs; send keys with bg_key")
    }
    let target = try backgroundKeyWindow(id)
    let presses = try text.replacingOccurrences(of: "\r\n", with: "\n").unicodeScalars.map { character in
        switch character {
        case "\n", "\r": return try keyPress(36)
        case "\t": return try keyPress(48)
        default: return try keyPress(0, units: Array(String(character).utf16))
        }
    }
    var result = try post(presses, to: target, for: "bg_type")
    result["posted"] = presses.count
    return result
}

/// `bg_key`: send one key press by virtual keycode, with Shift and/or Alt at most. Shortcuts with
/// Command or Control are handled by the menu and the app in front.
func bgKey(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["pid", "window_id", "key", "modifiers"])
    let id = try requestedWindow(req)
    let code = try inputInteger(req, "key", lower: 0, upper: 65535)
    let flags = try inputModifiers(req)
    guard !modifierKeyCodes.contains(code) else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "a modifier key does nothing on its own in a "
            + "background window")
    }
    guard flags.isDisjoint(with: [.maskCommand, .maskControl]) else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "shortcuts with cmd or ctrl do not reach a "
            + "background window; use ax_act on the menu item")
    }
    var result = try post([try keyPress(code, flags: flags)], to: try backgroundKeyWindow(id), for: "bg_key")
    result["posted_key"] = code
    result["modifiers"] = req["modifiers"] as? [String] ?? []
    return result
}
