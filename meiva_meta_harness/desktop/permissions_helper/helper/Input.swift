// Synthetic mouse and keyboard input, the corner fail-safe that stops it, and the mouse button
// held across calls.

import CoreGraphics
import Foundation

// MARK: - Events

func inputDuration(_ req: [String: Any], maximum: Double) throws -> Double {
    let duration = try inputNumber(req, "duration_ms", defaultValue: 0)
    guard duration >= 0 && duration <= maximum
    else { throw OpError.bad("duration_ms must be in 0...\(maximum)") }
    return duration / 1000
}

func inputModifiers(_ req: [String: Any], legacyCmd: Bool = false) throws -> CGEventFlags {
    var names: [String] = []
    if let raw = req["modifiers"] {
        guard let values = raw as? [String], values.count <= 4, Set(values).count == values.count
        else { throw OpError.bad("modifiers must be a list of distinct shift/ctrl/alt/cmd names") }
        names = values
    }
    var flags: CGEventFlags = legacyCmd ? .maskCommand : []
    for name in names {
        switch name {
        case "shift": flags.insert(.maskShift)
        case "ctrl": flags.insert(.maskControl)
        case "alt": flags.insert(.maskAlternate)
        case "cmd": flags.insert(.maskCommand)
        default: throw OpError.bad("unknown modifier: \(name)")
        }
    }
    return flags
}

/// A mouse button by name, with the event kinds that press, drag and release it.
struct MouseButtonKinds {
    let name: String
    let button: CGMouseButton
    let down: CGEventType
    let up: CGEventType
    let dragged: CGEventType
}

/// The request's `button` (default left): left, right or middle.
func inputMouseButton(_ req: [String: Any]) throws -> MouseButtonKinds {
    let name: String
    if let raw = req["button"] {
        guard let value = raw as? String else { throw OpError.bad("button must be left/right/middle") }
        name = value
    } else { name = "left" }
    switch name {
    case "left":
        return MouseButtonKinds(name: name, button: .left, down: .leftMouseDown, up: .leftMouseUp,
                                dragged: .leftMouseDragged)
    case "right":
        return MouseButtonKinds(name: name, button: .right, down: .rightMouseDown, up: .rightMouseUp,
                                dragged: .rightMouseDragged)
    case "middle":
        return MouseButtonKinds(name: name, button: .center, down: .otherMouseDown, up: .otherMouseUp,
                                dragged: .otherMouseDragged)
    default: throw OpError.bad("unknown mouse button: \(name)")
    }
}

/// The request's optional pointer position: both `x` and `y`, or neither.
func inputOptionalPoint(_ req: [String: Any]) throws -> CGPoint? {
    if req["x"] == nil && req["y"] == nil { return nil }
    guard req["x"] != nil, req["y"] != nil else { throw OpError.bad("x and y must be given together") }
    return CGPoint(x: try inputNumber(req, "x"), y: try inputNumber(req, "y"))
}

func inputMouseEvent(_ kind: CGEventType, _ point: CGPoint, _ button: CGMouseButton,
                     _ flags: CGEventFlags, count: Int64 = 0) throws -> CGEvent {
    guard let event = CGEvent(mouseEventSource: nil, mouseType: kind,
                              mouseCursorPosition: point, mouseButton: button)
    else { throw OpError.bad("could not create mouse event") }
    event.flags = flags
    event.setIntegerValueField(.mouseEventClickState, value: count)
    return event
}

func postInputEvent(_ event: CGEvent) {
    // Events are preallocated for safe release, but their timestamps describe posting.
    event.timestamp = DispatchTime.now().uptimeNanoseconds
    event.post(tap: .cghidEventTap)
}

/// Allocate modifier presses and their reverse releases before any input is posted. `held` are the
/// modifiers a held mouse button keeps down: they are not pressed again, and each event states them,
/// because a modifier event without them would let go of them.
func inputModifierPairs(_ flags: CGEventFlags, over held: CGEventFlags = []) throws -> [(CGEvent, CGEvent)] {
    let keys: [(CGEventFlags, CGKeyCode)] = [(.maskShift, 56), (.maskControl, 59),
                                           (.maskAlternate, 58), (.maskCommand, 55)]
    var active = held
    var pairs: [(CGEvent, CGEvent)] = []
    for (flag, code) in keys where flags.contains(flag) && !held.contains(flag) {
        guard let down = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: true),
              let up = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: false)
        else { throw OpError.bad("could not create modifier events") }
        up.type = .flagsChanged; up.flags = active
        active.insert(flag)
        down.type = .flagsChanged; down.flags = active
        pairs.append((down, up))
    }
    return pairs
}

func pressModifiers(_ pairs: [(CGEvent, CGEvent)]) {
    for pair in pairs { postInputEvent(pair.0) }
}

func releaseModifiers(_ pairs: [(CGEvent, CGEvent)]) {
    for pair in pairs.reversed() { postInputEvent(pair.1) }
}

// MARK: - Corner fail-safe

/// The user's stop gesture: the pointer parked at the top-left corner of the main display.
/// Distinct from `OpError` so `dispatch` can tag the reply `error_code: "user_abort"`.
struct UserAbort: Error {
    /// Where the pointer was when the check saw it, in CG global coordinates.
    let position: CGPoint
}

let userAbortMessage = "Stopped by the user: the mouse is parked at the top-left corner of the main " +
    "display. No desktop action runs while it stays there. Do not retry; tell the user and ask " +
    "how to proceed once they have moved the mouse away."

/// Longest uninterrupted sleep inside a held press, so a parked pointer is noticed quickly.
let failsafeSliceSeconds = 0.02

/// Throws `UserAbort` while the live pointer is at the main display's top-left corner. Both
/// points are CG global coordinates (origin top-left), so no AppKit flip is involved. The
/// corner is the display's real origin with sub-point tolerance: a display to the up-left
/// of the main one makes `x <= 0 && y <= 0` true across a whole quadrant. An unreadable
/// pointer is an error, never "not in the corner".
func cornerFailsafe() throws {
    guard let position = CGEvent(source: nil)?.location
    else { throw OpError.bad("could not read cursor position for the corner fail-safe") }
    let corner = CGDisplayBounds(CGMainDisplayID()).origin
    if abs(position.x - corner.x) < 1 && abs(position.y - corner.y) < 1 {
        throw UserAbort(position: position)
    }
}

/// Sleep `seconds` in short slices and re-check the corner after each, so a held press or a
/// gap between clicks is interrupted. When `up` is the pending mouse release, a stop moves it
/// to where the pointer is parked: releasing at the press point would complete the click, and
/// releasing anywhere else would move the user's pointer. Cleanup posts bypass this check.
func failsafeHold(_ seconds: Double, releasing up: CGEvent? = nil) throws {
    var remaining = seconds
    while remaining > 0 {
        let slice = min(remaining, failsafeSliceSeconds)
        Thread.sleep(forTimeInterval: slice)
        remaining -= slice
        do { try cornerFailsafe() } catch let abort as UserAbort {
            up?.location = abort.position
            throw abort
        }
    }
}

// MARK: - Held mouse buttons

/// How long a button Meiva holds may go without a mouse call before the helper releases it.
let heldIdleTimeoutSeconds = 30.0

/// How often the monitor looks at a held button while one is held.
let heldMonitorSeconds = 0.1

/// The one button Meiva pressed with `mouse_down` and has not released. Everything needed to
/// release it is allocated at the press, so a release can never fail for lack of an event.
final class HeldMouse {
    let kinds: MouseButtonKinds
    let flags: CGEventFlags
    let modifiers: [(CGEvent, CGEvent)]
    let up: CGEvent
    let pressedAt: Date
    var position: CGPoint
    var lastActivity: Date
    init(kinds: MouseButtonKinds, flags: CGEventFlags, modifiers: [(CGEvent, CGEvent)], up: CGEvent,
         position: CGPoint, now: Date) {
        self.kinds = kinds; self.flags = flags; self.modifiers = modifiers; self.up = up
        self.position = position; self.pressedAt = now; self.lastActivity = now
    }
}

/// Guards `heldMouse` and `heldNotices`: the socket thread presses and releases, the monitor
/// timer releases on a stop gesture or an idle hold.
private let heldMouseLock = NSLock()
private var heldMouse: HeldMouse?
private var heldNotices: [[String: Any]] = []

func heldMouseLog(_ message: String) {
    logLine("held mouse \(message)")
}

/// Refuse an action that cannot share the pointer with a button Meiva holds.
func requireNoHeldMouse(_ action: String) throws {
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    if let held = heldMouse {
        throw OpError.bad("\(action) refused: mouse button \(held.kinds.name) is held by Meiva; call mouse_up first")
    }
}

/// End the hold now (caller holds the lock): the button comes up at `point`, or where Meiva last
/// put the pointer, then the modifiers the press brought down.
@discardableResult
private func endHoldLocked(at point: CGPoint?) -> HeldMouse? {
    guard let held = heldMouse else { return nil }
    heldMouse = nil
    held.up.location = point ?? held.position
    postInputEvent(held.up)
    releaseModifiers(held.modifiers)
    stopHeldMouseMonitor()
    return held
}

/// End the hold because the helper, not the model, decided to, and leave a notice for the next
/// mouse call to report. Caller holds the lock.
private func autoReleaseLocked(reason: String, why: String, at point: CGPoint?, now: Date) {
    guard let held = endHoldLocked(at: point) else { return }
    let at = point ?? held.position
    let seconds = (now.timeIntervalSince(held.pressedAt) * 10).rounded() / 10
    let message = "mouse button \(held.kinds.name) was released automatically after \(seconds) s (\(why)) at "
        + String(format: "(%.0f, %.0f)", at.x, at.y) + "; the press you made with mouse_down is over"
    heldNotices.append(["button": held.kinds.name, "reason": reason, "x": Double(at.x), "y": Double(at.y),
                        "held_seconds": seconds, "message": message])
    heldMouseLog("\(held.kinds.name) button released: \(why)")
}

/// A stop gesture or an unattended hold ends the press. The user's stop gesture releases the
/// button where the pointer is parked, so the drop lands under their hand.
func releaseHeldMouseForStop(at point: CGPoint) {
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    autoReleaseLocked(reason: "failsafe", why: "the mouse was parked at the top-left corner", at: point,
                      now: Date())
}

/// The monitor's step while a button is held: a parked pointer ends the hold at once, an idle
/// hold ends after `heldIdleTimeoutSeconds`. An unreadable pointer never ends a hold by itself.
func heldMouseTick(now: Date = Date()) {
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    guard let held = heldMouse else { return }
    do { try cornerFailsafe() } catch let abort as UserAbort {
        // The badge goes with the stop, as it does for a refused action.
        stopCaptureIndicator()
        stopControlOverlay()
        autoReleaseLocked(reason: "failsafe", why: "the mouse was parked at the top-left corner",
                          at: abort.position, now: now)
        return
    } catch { }
    if now.timeIntervalSince(held.lastActivity) >= heldIdleTimeoutSeconds {
        autoReleaseLocked(reason: "idle_timeout",
                          why: "no mouse call for \(Int(heldIdleTimeoutSeconds)) s",
                          at: liveCursorPosition(), now: now)
    }
}

/// Hand the pending auto-release notices to the caller, once.
func takeHeldNotices() -> [[String: Any]] {
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    let notices = heldNotices
    heldNotices = []
    return notices
}

/// The pointer-movement event for `point`: a drag of the held button while Meiva holds one, a plain
/// move otherwise, carrying the held modifiers either way. Caller holds the lock.
private func pointerMovementLocked(_ point: CGPoint, _ flags: CGEventFlags) throws -> CGEvent {
    let held = heldMouse
    return try inputMouseEvent(held?.kinds.dragged ?? .mouseMoved, point, held?.kinds.button ?? .left,
                               flags.union(held?.flags ?? []))
}

/// Record that the held button's pointer moved: it stays held while the model keeps working.
private func noteHeldPointerLocked(_ point: CGPoint) {
    heldMouse?.position = point
    heldMouse?.lastActivity = Date()
}

/// Post a synthetic mouse click at a global screen coordinate (move + down + up).
/// Pass "double": true for a second click. Dispatch refuses it without the
/// Accessibility grant instead of posting events macOS would silently drop.
func click(_ req: [String: Any]) throws -> [String: Any] {
    let x = try inputNumber(req, "x"), y = try inputNumber(req, "y")
    let double = try inputBool(req, "double")
    let count = try inputInteger(req, "click_count", lower: 1, upper: 3, defaultValue: double ? 2 : 1)
    if double && count != 2 { throw OpError.bad("double=true requires click_count=2") }
    let duration = try inputDuration(req, maximum: 5000)
    let flags = try inputModifiers(req)
    let kinds = try inputMouseButton(req)
    let name = kinds.name, button = kinds.button, downKind = kinds.down, upKind = kinds.up
    try requireNoHeldMouse("click")
    let point = CGPoint(x: x, y: y)
    let move = try inputMouseEvent(.mouseMoved, point, button, flags)
    let pairs = try (1...count).map { index in
        (try inputMouseEvent(downKind, point, button, flags, count: Int64(index)),
         try inputMouseEvent(upKind, point, button, flags, count: Int64(index)))
    }
    let modifiers = try inputModifierPairs(flags)
    func once(_ pair: (CGEvent, CGEvent)) throws {
        postInputEvent(pair.0)
        defer { postInputEvent(pair.1) }
        try failsafeHold(duration, releasing: pair.1)
    }
    pressModifiers(modifiers)
    defer { releaseModifiers(modifiers) }
    postInputEvent(move)
    for (index, pair) in pairs.enumerated() {
        try once(pair)
        if index + 1 < pairs.count { try failsafeHold(0.075) }
    }
    return ["clicked": ["x": x, "y": y], "double": count == 2, "button": name, "click_count": count]
}

/// A bounded straight-line drag with `button` (default left) and `modifiers` held from before the
/// press until after the release, which is the reverse order of their pressing. Prepare every
/// event before pressing, so allocation failures cannot leave the button down. The release
/// remains local to this call even if the requesting socket disconnects while the synchronous
/// action runs. The corner fail-safe is checked before every movement; see `cornerFailsafe`.
func drag(_ req: [String: Any]) throws -> [String: Any] {
    func coordinate(_ key: String) throws -> Double {
        guard let number = req[key] as? NSNumber,
              CFGetTypeID(number) != CFBooleanGetTypeID(), number.doubleValue.isFinite
        else { throw OpError.bad("drag needs finite numeric \(key)") }
        return number.doubleValue
    }
    let sx = try coordinate("start_x"), sy = try coordinate("start_y")
    let ex = try coordinate("end_x"), ey = try coordinate("end_y")
    let kinds = try inputMouseButton(req)
    let flags = try inputModifiers(req)
    try requireNoHeldMouse("drag")
    func event(_ kind: CGEventType, _ x: Double, _ y: Double) throws -> CGEvent {
        guard let ev = CGEvent(mouseEventSource: nil, mouseType: kind,
                               mouseCursorPosition: CGPoint(x: x, y: y), mouseButton: kinds.button)
        else { throw OpError.bad("could not create drag mouse event") }
        ev.flags = flags
        return ev
    }
    let move = try event(.mouseMoved, sx, sy)
    let down = try event(kinds.down, sx, sy)
    let up = try event(kinds.up, ex, ey)
    let steps = 12
    let movements = try (1...steps).map { step in
        let fraction = Double(step) / Double(steps)
        return try event(kinds.dragged,
                         sx * (1 - fraction) + ex * fraction,
                         sy * (1 - fraction) + ey * fraction)
    }
    let modifiers = try inputModifierPairs(flags)
    pressModifiers(modifiers)
    // Deferred in this order so the button comes up before the modifiers do, also on a stop.
    defer { releaseModifiers(modifiers) }
    postInputEvent(move)
    postInputEvent(down)
    defer { postInputEvent(up) }
    var last = CGPoint(x: sx, y: sy)
    for movement in movements {
        Thread.sleep(forTimeInterval: 0.01)
        // A stop releases under the pointer; an unreadable pointer releases at the last
        // point sent. Neither returns the pointer to the planned end.
        do { try cornerFailsafe() } catch {
            up.location = (error as? UserAbort)?.position ?? last
            throw error
        }
        postInputEvent(movement)
        last = movement.location
    }
    return ["start": ["x": sx, "y": sy], "end": ["x": ex, "y": ey], "button": kinds.name]
}

/// Press a button and keep it down across calls (until `mouse_up`, a stop gesture, the idle
/// bound or `mouse_release_all`). `x`/`y` are optional, both or neither: without them the press
/// is where the pointer is. `modifiers` come down first and stay down until the release. Only
/// one button can be held at a time; a second press, or one with a button already held, is an
/// error, and no event is posted. The events that release it are allocated here.
func mouseDown(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["x", "y", "button", "modifiers"])
    let kinds = try inputMouseButton(req)
    let flags = try inputModifiers(req)
    let requested = try inputOptionalPoint(req)
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    if let current = heldMouse {
        throw OpError.bad("mouse button \(current.kinds.name) is already held by Meiva; call mouse_up first")
    }
    guard let point = requested ?? liveCursorPosition()
    else { throw OpError.bad("could not read cursor position for mouse_down") }
    let move = try inputMouseEvent(.mouseMoved, point, kinds.button, flags)
    let down = try inputMouseEvent(kinds.down, point, kinds.button, flags, count: 1)
    let up = try inputMouseEvent(kinds.up, point, kinds.button, flags, count: 1)
    let modifiers = try inputModifierPairs(flags)
    pressModifiers(modifiers)
    if requested != nil { postInputEvent(move) }
    postInputEvent(down)
    heldMouse = HeldMouse(kinds: kinds, flags: flags, modifiers: modifiers, up: up, position: point,
                          now: Date())
    startHeldMouseMonitor()
    return ["pressed": ["x": Double(point.x), "y": Double(point.y)], "button": kinds.name,
            "modifiers": req["modifiers"] as? [String] ?? []]
}

/// Release the button `mouse_down` pressed, at `x`/`y` when given (the pointer is dragged there
/// first, as a hand would) and otherwise where the pointer is. A button Meiva does not hold is an
/// error that says so, and names an automatic release when that is why. The modifiers the press
/// brought down come up after the button, in reverse order.
func mouseUp(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["x", "y", "button"])
    let kinds = try inputMouseButton(req)
    let requested = try inputOptionalPoint(req)
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    guard let held = heldMouse, held.kinds.name == kinds.name else {
        var message = "mouse button \(kinds.name) is not held by Meiva; mouse_up needs an earlier mouse_down"
        if let index = heldNotices.firstIndex(where: { ($0["button"] as? String) == kinds.name }) {
            message += ". " + (heldNotices.remove(at: index)["message"] as? String ?? "")
        } else if let other = heldMouse {
            message += ", and button \(other.kinds.name) is the one held"
        }
        throw OpError.bad(message)
    }
    let target = requested ?? liveCursorPosition() ?? held.position
    var dragged: CGEvent?
    if requested != nil && target != held.position {
        dragged = try inputMouseEvent(held.kinds.dragged, target, held.kinds.button, held.flags)
    }
    if let dragged = dragged { postInputEvent(dragged) }
    endHoldLocked(at: target)
    return ["released": ["x": Double(target.x), "y": Double(target.y)], "button": kinds.name,
            "held_ms": Int(Date().timeIntervalSince(held.pressedAt) * 1000)]
}

/// Release whatever Meiva holds, quietly: the daemon's cleanup when the screen is handed over. Not
/// stoppable by the fail-safe and no notice is left, because the caller asked for it.
func mouseReleaseAll(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: [])
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    guard let held = endHoldLocked(at: liveCursorPosition()) else { return ["released": []] }
    return ["released": [held.kinds.name]]
}

/// Post a single key down/up by virtual keycode, optionally with Command held.
/// Flags are set explicitly (0 when no modifier) so a plain key after a Cmd+key
/// event cannot inherit a stale Command flag. Dispatch refuses it without the
/// Accessibility grant instead of posting events macOS would silently drop.
/// The modifiers of a held mouse button stay down around it and apply to it, so the hold cannot end
/// inside it. One of those modifiers is refused as the key: its release would let go of the held one.
func key(_ req: [String: Any]) throws -> [String: Any] {
    let code = try inputInteger(req, "code", lower: 0, upper: 65535)
    let cmd = try inputBool(req, "cmd")
    let flags = try inputModifiers(req, legacyCmd: cmd)
    let duration = try inputDuration(req, maximum: 10000)
    guard let down = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(code), keyDown: true),
          let up = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(code), keyDown: false)
    else { throw OpError.bad("could not create key event") }
    let modifier: CGEventFlags
    switch code {
    case 54, 55: modifier = .maskCommand
    case 56, 60: modifier = .maskShift
    case 58, 61: modifier = .maskAlternate
    case 59, 62: modifier = .maskControl
    default: modifier = []
    }
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    let held = heldMouse?.flags ?? []
    guard held.isDisjoint(with: modifier) else {
        throw OpError.bad("key \(code) is a modifier the held mouse button keeps down; call mouse_up first")
    }
    if !modifier.isEmpty { down.type = .flagsChanged; up.type = .flagsChanged }
    down.flags = flags.union(held).union(modifier)
    up.flags = down.flags.subtracting(modifier)
    let modifiers = try inputModifierPairs(flags.subtracting(modifier), over: held)
    pressModifiers(modifiers)
    defer { releaseModifiers(modifiers) }
    postInputEvent(down)
    defer { postInputEvent(up) }
    try failsafeHold(duration)
    return ["key": code, "cmd": flags.contains(.maskCommand)]
}

/// Move the cursor to (x, y) then post a vertical scroll of `dy` pixels (negative
/// scrolls toward older content). Dispatch refuses it without the Accessibility
/// grant instead of posting events macOS would silently drop.
func scroll(_ req: [String: Any]) throws -> [String: Any] {
    let x = try inputNumber(req, "x"), y = try inputNumber(req, "y")
    let dy = try inputInteger(req, "dy", lower: Int(Int32.min), upper: Int(Int32.max))
    let dx = try inputInteger(req, "dx", lower: Int(Int32.min), upper: Int(Int32.max), defaultValue: 0)
    let flags = try inputModifiers(req)
    let point = CGPoint(x: x, y: y)
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    let move = try pointerMovementLocked(point, flags)
    guard let event = CGEvent(scrollWheelEvent2Source: nil, units: .pixel,
                             wheelCount: 2, wheel1: Int32(dy), wheel2: Int32(dx), wheel3: 0)
    else { throw OpError.bad("could not create scroll event") }
    event.flags = flags.union(heldMouse?.flags ?? [])
    let modifiers = try inputModifierPairs(flags, over: heldMouse?.flags ?? [])
    pressModifiers(modifiers)
    defer { releaseModifiers(modifiers) }
    postInputEvent(move)
    postInputEvent(event)
    noteHeldPointerLocked(point)
    return ["scrolled": dy, "dx": dx]
}

/// Move the pointer. While Meiva holds a button this is a drag of that button, so the target app
/// sees a drag and not a plain move; the held modifiers ride along.
func mouseMove(_ req: [String: Any]) throws -> [String: Any] {
    let x = try inputNumber(req, "x"), y = try inputNumber(req, "y")
    let flags = try inputModifiers(req)
    let point = CGPoint(x: x, y: y)
    heldMouseLock.lock(); defer { heldMouseLock.unlock() }
    let event = try pointerMovementLocked(point, flags)
    let modifiers = try inputModifierPairs(flags, over: heldMouse?.flags ?? [])
    pressModifiers(modifiers)
    defer { releaseModifiers(modifiers) }
    postInputEvent(event)
    noteHeldPointerLocked(point)
    return ["moved": ["x": x, "y": y]]
}

/// Longest text of one `type`, in Unicode code points. A key press takes at least one of them, so this
/// also bounds the events allocated before the first is posted, and the time other requests wait.
private let typeTextLimit = 16_384

/// Type a UTF-8 string as synthetic keyboard input. Dispatch refuses it without
/// the Accessibility grant instead of posting events macOS would silently drop.
/// The text goes as Unicode payloads cut between code points. As in `bg_type`, a line break (CRLF
/// counts as one) and a tab are the real Return and Tab keys: AppKit runs a payload that starts with
/// one as that key alone and drops the text after it. The corner fail-safe is checked before every
/// key press. No error carries the text, which may be a secret.
func typeText(_ req: [String: Any]) throws -> [String: Any] {
    guard let text = req["text"] as? String else { throw OpError.bad("type needs string text") }
    guard text.unicodeScalars.count <= typeTextLimit else {
        throw OpError.bad("text must have at most \(typeTextLimit) code points; send a longer one in parts")
    }
    // One event delivers about 20 UTF-16 units and drops the rest without an error.
    let payloadLimit = 20
    var presses: [KeyPress] = []
    var units: [UInt16] = []
    func endPayload() throws {
        if !units.isEmpty { presses.append(try keyPress(0, units: units)) }
        units = []
    }
    for character in text.replacingOccurrences(of: "\r\n", with: "\n").unicodeScalars {
        switch character {
        case "\n", "\r": try endPayload(); presses.append(try keyPress(36))
        case "\t": try endPayload(); presses.append(try keyPress(48))
        default:
            let next = Array(String(character).utf16)
            if units.count + next.count > payloadLimit { try endPayload() }
            units += next
        }
    }
    try endPayload()
    for press in presses {
        try cornerFailsafe()
        postInputEvent(press.down)
        postInputEvent(press.up)
    }
    return ["typed": text.count]
}

// MARK: - Held mouse monitor

private var heldMonitor: DispatchSourceTimer?

/// Start the timer that watches a held button (caller holds the lock). It exists only while a
/// button is held: it looks for the stop gesture and for an unattended hold.
func startHeldMouseMonitor() {
    guard heldMonitor == nil else { return }
    let timer = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "meiva.held-mouse"))
    timer.schedule(deadline: .now() + heldMonitorSeconds, repeating: heldMonitorSeconds)
    timer.setEventHandler { heldMouseTick() }
    timer.resume()
    heldMonitor = timer
}

func stopHeldMouseMonitor() {
    heldMonitor?.cancel()
    heldMonitor = nil
}
