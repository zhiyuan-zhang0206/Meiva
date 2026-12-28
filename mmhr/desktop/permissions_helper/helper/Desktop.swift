// The login session as the helper finds it: running applications, windows, the main display, the
// pointer and the clipboard.

import AppKit
import ScreenCaptureKit

// MARK: - Applications and windows

/// Let AppKit process bounded queued updates before reading running-app state.
func refreshAppKit() {
    _ = RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.01))
}

func selectedRunningApp(_ req: [String: Any]) throws -> NSRunningApplication {
    refreshAppKit()
    let matches: [NSRunningApplication]
    if req["pid"] != nil && req["bundle_id"] == nil {
        let pid = try inputInteger(req, "pid", lower: 1, upper: Int(Int32.max))
        matches = NSWorkspace.shared.runningApplications.filter { Int($0.processIdentifier) == pid }
    } else if req["bundle_id"] != nil && req["pid"] == nil {
        guard let bundle = req["bundle_id"] as? String, !bundle.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        else { throw OpError.bad("bundle_id must be a nonempty string") }
        matches = NSWorkspace.shared.runningApplications.filter { $0.bundleIdentifier == bundle }
    } else { throw OpError.bad("app target needs exactly pid or bundle_id") }
    guard matches.count == 1 else { throw OpError.bad("app target is missing or ambiguous") }
    guard !matches[0].isTerminated else { throw OpError.bad("app target has terminated") }
    return matches[0]
}

func listApps() -> [String: Any] {
    refreshAppKit()
    let apps: [[String: Any]] = NSWorkspace.shared.runningApplications.filter { !$0.isTerminated }.map {
        ["pid": Int($0.processIdentifier), "name": $0.localizedName as Any? ?? NSNull(),
         "bundle_id": $0.bundleIdentifier as Any? ?? NSNull()]
    }
    return ["apps": apps]
}

func listWindows(_ req: [String: Any]) throws -> [String: Any] {
    guard CGPreflightScreenCaptureAccess() else {
        throw OpError.bad("Screen Recording grant missing: window inventory metadata is unavailable")
    }
    var selectedPid: pid_t?
    if let raw = req["app"] {
        guard let selector = raw as? String, !selector.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        else { throw OpError.bad("app must be a nonempty name or bundle_id") }
        refreshAppKit()
        let matches = NSWorkspace.shared.runningApplications.filter {
            !$0.isTerminated && ($0.localizedName == selector || $0.bundleIdentifier == selector)
        }
        guard matches.count == 1 else { throw OpError.bad("app selector is missing or ambiguous") }
        selectedPid = matches[0].processIdentifier
    }
    guard let inventory = CGWindowListCopyWindowInfo(.optionAll, kCGNullWindowID) as? [[String: Any]]
    else { throw OpError.bad("window inventory is unavailable in this login session") }
    var windows: [[String: Any]] = []
    for window in inventory {
        guard (window[kCGWindowLayer as String] as? Int) == 0,
              let pid = window[kCGWindowOwnerPID as String] as? Int, pid != Int(getpid()),
              let id = window[kCGWindowNumber as String] as? Int,
              let rawBounds = window[kCGWindowBounds as String] as? [String: Any],
              let bounds = CGRect(dictionaryRepresentation: rawBounds as CFDictionary),
              bounds.width > 0, bounds.height > 0
        else { continue }
        if let chosen = selectedPid, pid != Int(chosen) { continue }
        windows.append(["window_id": id, "pid": pid,
            "owner": window[kCGWindowOwnerName as String] ?? NSNull(),
            "title": window[kCGWindowName as String] ?? NSNull(),
            "x": bounds.minX, "y": bounds.minY, "w": bounds.width, "h": bounds.height,
            "on_screen": window[kCGWindowIsOnscreen as String] as? Bool ?? false])
    }
    return ["windows": windows]
}

/// Explicit foreground activation; confirm the actual focused application's PID through AX.
func focusApp(_ req: [String: Any]) throws -> [String: Any] {
    let app = try selectedRunningApp(req)
    guard app.activate(options: []) else { throw OpError.bad("app activation was refused") }
    let system = AXUIElementCreateSystemWide()
    AXUIElementSetMessagingTimeout(system, 0.2)
    let deadline = Date(timeIntervalSinceNow: 1)
    repeat {
        refreshAppKit()
        var focused: CFTypeRef?
        if AXUIElementCopyAttributeValue(system, kAXFocusedApplicationAttribute as CFString, &focused) == .success,
           let focused = focused, CFGetTypeID(focused) == AXUIElementGetTypeID() {
            var pid: pid_t = 0
            if AXUIElementGetPid(focused as! AXUIElement, &pid) == .success, pid == app.processIdentifier {
                return ["focused": true, "pid": Int(pid)]
            }
        }
    } while Date() < deadline
    throw OpError.bad("app activation was requested but focused PID could not be confirmed; capture again")
}

/// Report the frontmost application's display name, or "" when none is focused.
/// Read-only: the `frontmost_app` tool returns it, `window_info`, `ax_tree` and snapshot
/// `include_ax` default to it when the caller names no app, and the daemon records it as
/// the `app` field of every `computer_action` audit row. Nothing is gated on it.
func frontmostApp() -> [String: Any] {
    refreshAppKit()
    let app = NSWorkspace.shared.frontmostApplication
    return ["app": app?.localizedName ?? ""]
}

/// Report the geometry of an app's normal (layer-0) window via the window-server
/// list. Works even when the accessibility tree is unavailable. Reading other
/// apps' window owner names requires the Screen Recording grant.
func windowInfo(_ req: [String: Any]) throws -> [String: Any] {
    guard let owner = req["owner"] as? String else { throw OpError.bad("window_info needs string owner") }
    let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] ?? []
    for w in list {
        guard (w[kCGWindowOwnerName as String] as? String) == owner,
              (w[kCGWindowLayer as String] as? Int) == 0,
              let bounds = w[kCGWindowBounds as String] as? [String: Any]
        else { continue }
        var rect = CGRect.zero
        guard CGRectMakeWithDictionaryRepresentation(bounds as CFDictionary, &rect) else { continue }
        if rect.width > 200, rect.height > 200 {
            return ["owner": owner, "x": rect.minX, "y": rect.minY, "w": rect.width, "h": rect.height]
        }
    }
    throw OpError.bad("no normal window for \(owner)")
}

/// The shareable window with this window-server ID, only when it belongs to `pid`.
func ownedWindow(in content: SCShareableContent, id: Int, pid: Int) throws -> SCWindow {
    guard pid != Int(getpid()), let window = content.windows.first(where: {
        Int($0.windowID) == id && Int($0.owningApplication?.processID ?? 0) == pid
    }) else { throw OpError.bad("window target is stale or does not belong to the requested PID") }
    return window
}

// MARK: - Session, display and pointer

/// Report whether the login session is locked or off-console, so the caller can
/// refuse GUI automation that a locked screen would silently drop.
func sessionInfo() -> [String: Any] {
    let d = (CGSessionCopyCurrentDictionary() as? [String: Any]) ?? [:]
    return [
        "locked": (d["CGSSessionScreenIsLocked"] as? Int) == 1,
        "on_console": (d["kCGSSessionOnConsoleKey"] as? Int) == 1,
    ]
}

/// Report the main display's geometry in LOGICAL points plus the
/// physical<->logical scale factor. Computer-use callers map screenshot pixels
/// (physical) to click coordinates (logical) via `scale`. On a 1x display,
/// physical and logical coordinates match.
///
/// The scale is derived from CoreGraphics' live display mode (pixel size vs
/// point size) instead of `NSScreen.backingScaleFactor`: AppKit caches screen
/// objects per process and only refreshes them on a screen-parameters
/// notification, which a process without an event loop may never receive —
/// the helper reported scale 2 while the live display, the same session's
/// NSScreen, and the captured PNG all said 1x, halving every
/// click. Measuring from the live display mode avoids the cache.
func screenSize(_ req: [String: Any]) throws -> [String: Any] {
    let id = CGMainDisplayID()
    let bounds = CGDisplayBounds(id)
    let pixelW = CGDisplayPixelsWide(id)
    let scale = (pixelW > 0 && bounds.width > 0)
        ? Double(pixelW) / Double(bounds.width)
        : 1.0
    return [
        "x": Double(bounds.minX), "y": Double(bounds.minY),
        "w": Double(bounds.width), "h": Double(bounds.height),
        "scale": scale,
    ]
}

/// The pointer's live position in CG global coordinates, or nil when it cannot be read.
func liveCursorPosition() -> CGPoint? { CGEvent(source: nil)?.location }

func cursorPosition() throws -> [String: Any] {
    guard let event = CGEvent(source: nil) else { throw OpError.bad("could not read cursor position") }
    return ["x": event.location.x, "y": event.location.y]
}

// MARK: - Clipboard

/// Longest clipboard text the helper reads or writes, in Unicode code points (what Python's
/// `len` counts). The Python input contract carries the same bound.
let clipboardMaxCharacters = 1_000_000

/// Read the clipboard's plain text and the types it holds. `text` is null when it holds no plain
/// text (never a made-up empty string); a text beyond the bound is cut and flagged `truncated`,
/// with `length` still counting the whole. Observation only: it changes nothing, and neither the
/// text nor any part of it is logged or put into an error here.
func clipboardRead(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: [])
    let board = NSPasteboard.general
    let types = (board.types ?? []).map { $0.rawValue }
    guard let full = board.string(forType: .string) else {
        return ["text": NSNull(), "types": types, "length": 0, "truncated": false]
    }
    let scalars = full.unicodeScalars
    let length = scalars.count
    if length <= clipboardMaxCharacters {
        return ["text": full, "types": types, "length": length, "truncated": false]
    }
    var kept = String.UnicodeScalarView()
    kept.append(contentsOf: scalars.prefix(clipboardMaxCharacters))
    return ["text": String(kept), "types": types, "length": length, "truncated": true]
}

/// Replace the clipboard with plain text (`public.utf8-plain-text`) and nothing else. The reply
/// carries the length only, and no error here carries the text: it may be a secret.
func clipboardWrite(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["text"])
    guard let text = req["text"] as? String else { throw OpError.bad("clipboard_write needs string text") }
    let length = text.unicodeScalars.count
    guard length <= clipboardMaxCharacters
    else { throw OpError.bad("clipboard text exceeds \(clipboardMaxCharacters) characters") }
    let board = NSPasteboard.general
    board.clearContents()
    guard board.setString(text, forType: .string) else { throw OpError.bad("the clipboard did not accept the text") }
    return ["length": length]
}
