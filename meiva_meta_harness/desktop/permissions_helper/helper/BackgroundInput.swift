// Input for one window that stays where it is: a press through accessibility, and keystrokes sent
// to the process that owns the window. Public API only. Nothing here moves the pointer, reorders
// windows or brings an app forward, and nothing here falls back to the input that does.

import AppKit

/// A background action refused before anything was performed or posted, so the caller can safely
/// choose another way. `dispatch` tags the reply `error_code: "background_refused"`. An action
/// that was attempted and failed is an `OpError`, never this.
struct BackgroundRefused: Error {
    let reason: String
    let hint: String
}

/// Longest wait for one accessibility answer, so a hung app cannot hold the socket.
private let backgroundMessagingTimeout: Float = 2

/// How far above the element under the point a pressable one is looked for.
private let backgroundAncestorLimit = 8

// MARK: - Target window

/// The window an action is for: where it is now (logical points, top-left origin) and the
/// accessibility element that stands for it.
private struct BackgroundWindow {
    let app: NSRunningApplication
    let axApp: AXUIElement
    let window: AXUIElement
    let bounds: CGRect
    let id: IndicatorWindow
}

/// The size the caller last saw the window at, when it gives one. Its position is not compared: a
/// window that only moved is still the window the caller means.
private func requireExpectedSize(_ req: [String: Any], _ size: CGSize) throws {
    guard ["expected_width", "expected_height", "size_tolerance"].contains(where: { req[$0] != nil }) else { return }
    let width = try inputNumber(req, "expected_width"), height = try inputNumber(req, "expected_height")
    let tolerance = try inputNumber(req, "size_tolerance", defaultValue: 1)
    guard tolerance >= 0 else { throw OpError.bad("size_tolerance must not be negative") }
    guard abs(size.width - width) <= tolerance, abs(size.height - height) <= tolerance else {
        throw BackgroundRefused(reason: "window_changed", hint: "the window is now \(size.width) x \(size.height) "
            + "points, not \(width) x \(height); take a new snapshot of it")
    }
}

/// Resolve `pid` + `window_id` to a normal on-screen window and its accessibility element. Public API
/// has no direct mapping between the two, so they are matched by frame, and anything but exactly one
/// match is refused.
private func backgroundWindow(_ req: [String: Any]) throws -> BackgroundWindow {
    let pid = try inputInteger(req, "pid", lower: 1, upper: Int(Int32.max))
    let id = IndicatorWindow(pid: pid, windowID: try inputInteger(req, "window_id", lower: 1, upper: Int(UInt32.max)))
    guard let app = try? selectedRunningApp(["pid": pid]),
          let live = onScreenWindows().first(where: { $0.pid == id.pid && $0.id == id.windowID && $0.layer == 0 })
    else {
        throw BackgroundRefused(reason: "window_gone", hint: "the window is closed, minimized or on another "
            + "Space; call list_windows again")
    }
    try requireExpectedSize(req, live.bounds.size)
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, backgroundMessagingTimeout)
    var windows: CFTypeRef?
    AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &windows)
    let matches = axElements(windows).filter { window in
        AXUIElementSetMessagingTimeout(window, backgroundMessagingTimeout)
        guard let frame = axWindowFrame(window) else { return false }
        return indicatorWindow(axFrame: frame, pid: pid) == id
    }
    guard matches.count == 1 else {
        throw BackgroundRefused(reason: "window_ambiguous", hint: "\(matches.count) accessibility windows match "
            + "this window; use ax_tree and ax_act instead")
    }
    return BackgroundWindow(app: app, axApp: axApp, window: matches[0], bounds: live.bounds, id: id)
}

/// Run `action` with the capture badge on the target window, and report whether a different app is
/// in front right after it: an app may bring itself forward when it handles the action, and nothing
/// here can prevent that. AppKit is refreshed first both times, or it would answer from its cache.
private func actInBackground(_ target: BackgroundWindow, _ action: () -> Void) -> [String: Any] {
    refreshAppKit()
    let before = NSWorkspace.shared.frontmostApplication?.processIdentifier
    captureIndicator.hold(target.id, seconds: indicatorHoldSeconds)
    action()
    refreshAppKit()
    let after = NSWorkspace.shared.frontmostApplication?.processIdentifier
    return ["frontmost_changed": after != before, "pid": target.id.pid, "window_id": target.id.windowID]
}

// MARK: - Click

private func axWindow(of element: AXUIElement, is window: AXUIElement) -> Bool {
    if CFEqual(element, window) { return true }
    var owner: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, kAXWindowAttribute as CFString, &owner) == .success,
          let owner = owner else { return false }
    return CFEqual(owner, window)
}

/// The element a press at `hit` means: `hit` itself or its nearest ancestor that offers a press. The
/// search ends below the window, which is never pressed.
private func pressable(from hit: AXUIElement, in window: AXUIElement) throws
    -> (element: AXUIElement, role: String?, label: String?) {
    let attributes = [kAXRoleAttribute, kAXTitleAttribute, kAXDescriptionAttribute, kAXEnabledAttribute,
                      kAXParentAttribute]
    var next: AXUIElement? = hit
    for _ in 0...backgroundAncestorLimit {
        guard let element = next, !CFEqual(element, window) else { break }
        AXUIElementSetMessagingTimeout(element, backgroundMessagingTimeout)
        guard let values = axBatch(element, attributes) else { break }
        if axActionNames(element).contains(kAXPressAction) {
            guard axFlag(values[3]) != false else {
                throw BackgroundRefused(reason: "element_disabled", hint: "the control at this point is disabled")
            }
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
    let x = try inputNumber(req, "x"), y = try inputNumber(req, "y")
    var target = try backgroundWindow(req)
    if !axFrameworkHint(target.app).isEmpty {
        pruneAXTables()
        switch axEnableChromiumAccessibility(target.axApp, pid: target.app.processIdentifier) {
        case "failed":
            throw BackgroundRefused(reason: "ax_unavailable", hint: "the app refused to turn on accessibility; "
                + "call focus_app, then click normally")
        case "set":
            // The switch is remembered by PID until its recorded owner quits.
            recordAXWalk(target.app)
            // Waiting for the app's tree can outlast a window move.
            target = try backgroundWindow(req)
        default: break
        }
    }
    guard x >= 0, y >= 0, x < target.bounds.width, y < target.bounds.height else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "the point is outside the window, which is "
            + "\(target.bounds.width) x \(target.bounds.height) points")
    }
    var found: AXUIElement?
    guard AXUIElementCopyElementAtPosition(target.axApp, Float(target.bounds.minX + x),
                                           Float(target.bounds.minY + y), &found) == .success,
          let hit = found
    else {
        throw BackgroundRefused(reason: "no_press_action", hint: "the app reports no element at this point")
    }
    AXUIElementSetMessagingTimeout(hit, backgroundMessagingTimeout)
    guard axWindow(of: hit, is: target.window) else {
        throw BackgroundRefused(reason: "covered_by_same_app", hint: "another window or menu of the same app is "
            + "in front at this point; deal with that one first")
    }
    let control = try pressable(from: hit, in: target.window)
    var status = AXError.success
    var result = actInBackground(target) {
        status = AXUIElementPerformAction(control.element, kAXPressAction as CFString)
    }
    guard status == .success || status == .cannotComplete
    else { throw OpError.bad("bg_click press failed: AXError \(status.rawValue)") }
    result["pressed"] = status == .success
    if status == .cannotComplete { result["unanswered"] = true }
    if let role = control.role { result["role"] = role }
    if let label = control.label { result["label"] = String(label.prefix(80)) }
    return result
}

// MARK: - Keyboard

/// The modifiers that reach a background window. Shortcuts with Command or Control are handled by
/// the menu and the app in front.
private let backgroundModifiers: [String: CGEventFlags] = ["shift": .maskShift, "alt": .maskAlternate]

/// Virtual keycodes of the modifier keys themselves (Command through Fn).
private let modifierKeyCodes = 54...63

/// The window keystrokes may be sent to: a process routes them to its own focused window, and only
/// native AppKit apps take them while in the background. Mac Catalyst apps are told apart by the
/// UIKit device families their Info.plist declares.
private func backgroundKeyWindow(_ req: [String: Any]) throws -> BackgroundWindow {
    guard CGPreflightPostEventAccess() else {
        throw OpError.bad("macOS does not let this helper post events, so nothing was sent; enable "
            + "MeivaPermissionsHelper in System Settings > Privacy & Security > Accessibility")
    }
    let target = try backgroundWindow(req)
    let info = target.app.bundleURL.flatMap { Bundle(url: $0) }
    guard axFrameworkHint(target.app).isEmpty, info?.object(forInfoDictionaryKey: "UIDeviceFamily") == nil else {
        throw BackgroundRefused(reason: "unsupported_app", hint: "background keystrokes reach native AppKit apps "
            + "only, not Chromium, Electron or Mac Catalyst apps; use ax_act set_value")
    }
    var focused: CFTypeRef?
    guard AXUIElementCopyAttributeValue(target.axApp, kAXFocusedWindowAttribute as CFString, &focused) == .success,
          let focused = focused, CFEqual(focused, target.window)
    else {
        throw BackgroundRefused(reason: "not_focused_window", hint: "the window is not its app's focused window; "
            + "use ax_act set_value, or call focus_app first")
    }
    return target
}

/// The down and up events of one key. The flags are set even when there are none: a new event may
/// carry the modifiers the user is holding for the app in front.
private func keyPress(_ code: Int, flags: CGEventFlags = [], units: [UInt16] = []) throws -> [CGEvent] {
    try [true, false].map { down in
        guard let event = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(code), keyDown: down)
        else { throw OpError.bad("could not create key event") }
        event.flags = flags
        if !units.isEmpty { event.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units) }
        return event
    }
}

private func post(_ events: [CGEvent], to target: BackgroundWindow) -> [String: Any] {
    actInBackground(target) {
        for event in events {
            // Every event is allocated before the first is sent; its timestamp describes the sending.
            event.timestamp = DispatchTime.now().uptimeNanoseconds
            event.postToPid(target.app.processIdentifier)
        }
    }
}

/// `bg_type`: send `text` to the window as one key press per Unicode code point, so that delivery
/// never depends on how much text one event may carry. A line break (CRLF counts as one) and a tab
/// are the real Return and Tab keys. The reply says `posted`, not typed: macOS gives no receipt. No
/// error here carries the text, which may be a secret.
func bgType(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["pid", "window_id", "text"])
    guard let text = req["text"] as? String, !text.isEmpty else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "text must be a nonempty string")
    }
    let target = try backgroundKeyWindow(req)
    let characters = text.replacingOccurrences(of: "\r\n", with: "\n").unicodeScalars
    let events = try characters.flatMap { character in
        switch character {
        case "\n", "\r": return try keyPress(36)
        case "\t": return try keyPress(48)
        default: return try keyPress(0, units: Array(String(character).utf16))
        }
    }
    var result = post(events, to: target)
    result["posted"] = characters.count
    return result
}

/// `bg_key`: send one key press by virtual keycode, with Shift and/or Alt at most.
func bgKey(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["pid", "window_id", "key", "modifiers"])
    guard let code = try? inputInteger(req, "key", lower: 0, upper: 65535), !modifierKeyCodes.contains(code) else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "key must be the virtual keycode of a key that "
            + "is not a modifier")
    }
    guard let modifiers = (req["modifiers"] ?? [String]()) as? [String], Set(modifiers).count == modifiers.count,
          modifiers.allSatisfy({ backgroundModifiers[$0] != nil })
    else {
        throw BackgroundRefused(reason: "unsupported_input", hint: "modifiers can only be shift and alt, each "
            + "once; for a menu shortcut use ax_act on the menu item")
    }
    let flags = CGEventFlags(modifiers.compactMap { backgroundModifiers[$0] })
    let target = try backgroundKeyWindow(req)
    var result = post(try keyPress(code, flags: flags), to: target)
    result["posted_key"] = code
    result["modifiers"] = modifiers
    return result
}
