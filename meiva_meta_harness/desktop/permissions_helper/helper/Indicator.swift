// What a person watching the Mac sees while Meiva works: the control overlay, and the system
// capture badge on the window an input lands on.

import AppKit
import ScreenCaptureKit

// MARK: - Control overlay

final class OverlayView: NSView {
    static let orange = NSColor(srgbRed: 237/255, green: 135/255, blue: 85/255, alpha: 1)
    var label = ""
    var badgeTop: CGFloat = 0

    override func draw(_ dirtyRect: NSRect) {
        let border = NSBezierPath(roundedRect: bounds.insetBy(dx: 3, dy: 3), xRadius: 14, yRadius: 14)
        border.lineWidth = 3
        border.setLineDash([10, 6], count: 2, phase: 0)
        Self.orange.setStroke()
        border.stroke()

        let style = NSMutableParagraphStyle()
        style.lineBreakMode = .byTruncatingTail
        let attributes: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 14, weight: .semibold),
            .foregroundColor: NSColor.white, .paragraphStyle: style,
        ]
        let text = label.components(separatedBy: .newlines).joined(separator: " ") as NSString
        let size = text.size(withAttributes: attributes)
        let width = min(ceil(size.width) + 40, bounds.width - 32)
        let pill = NSRect(x: floor(bounds.midX - width/2), y: badgeTop - 32, width: width, height: 32)
        NSColor(srgbRed: 41/255, green: 40/255, blue: 36/255, alpha: 0.94).setFill()
        NSBezierPath(roundedRect: pill, xRadius: 16, yRadius: 16).fill()
        Self.orange.setFill()
        NSBezierPath(ovalIn: NSRect(x: pill.minX + 12, y: pill.midY - 4, width: 8, height: 8)).fill()
        text.draw(in: NSRect(x: pill.minX + 27, y: floor(pill.midY - size.height/2),
                             width: width - 40, height: ceil(size.height)), withAttributes: attributes)
    }
}

/// The panel remains shareable to human observers. Only the helper's own captures exclude it.
final class ControlOverlay: NSPanel {
    private let badge = OverlayView()
    private var expiry: Timer?
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    init() {
        super.init(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel],
                   backing: .buffered, defer: false)
        isOpaque = false
        backgroundColor = .clear
        hasShadow = false
        ignoresMouseEvents = true
        hidesOnDeactivate = false
        level = .statusBar
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        animationBehavior = .none
        contentView = badge
        NotificationCenter.default.addObserver(self, selector: #selector(screenChanged),
            name: NSApplication.didChangeScreenParametersNotification, object: nil)
    }

    override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect { frameRect }

    @objc private func screenChanged() {
        if isVisible { _ = layoutOnMainDisplay() }
    }

    private func layoutOnMainDisplay() -> Bool {
        let main = CGMainDisplayID()
        guard let screen = NSScreen.screens.first(where: {
            ($0.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value == main
        }) else { return false }
        setFrame(screen.frame, display: false)
        badge.badgeTop = min(screen.visibleFrame.maxY, screen.frame.maxY - screen.safeAreaInsets.top)
            - screen.frame.minY - 12
        badge.needsDisplay = true
        return true
    }

    func show(label: String, seconds: Double) throws {
        guard layoutOnMainDisplay() else { throw OpError.bad("main display unavailable") }
        badge.label = label
        orderFrontRegardless()
        displayIfNeeded()
        expiry?.invalidate()
        let timer = Timer(timeInterval: seconds, repeats: false) { [weak self] _ in self?.hide() }
        RunLoop.main.add(timer, forMode: .common)
        expiry = timer
    }

    @discardableResult
    func hide() -> Bool {
        expiry?.invalidate()
        expiry = nil
        let visible = isVisible
        orderOut(nil)
        return visible
    }
}

private var controlOverlay: ControlOverlay?

func overlayShow(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: ["label", "ttl_seconds", "scope"])
    guard let label = (req["label"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
          (1...160).contains(label.count) else { throw OpError.bad("label must contain 1 to 160 characters") }
    let seconds = try inputNumber(req, "ttl_seconds")
    guard (1...3600).contains(seconds) else { throw OpError.bad("ttl_seconds must be in 1...3600") }
    guard let scope = (req["scope"] ?? "screen") as? String, ["screen", "app"].contains(scope)
    else { throw OpError.bad("scope must be screen or app") }
    let panel = controlOverlay ?? ControlOverlay()
    controlOverlay = panel
    try panel.show(label: label, seconds: seconds)
    return ["shown": true, "window_id": panel.windowNumber, "expires_in": seconds]
}

func overlayHide(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: [])
    return ["hidden": controlOverlay?.hide() ?? false]
}

/// The held-button monitor must never wait for AppKit while holding the mouse lock.
func stopControlOverlay() {
    if Thread.isMainThread { controlOverlay?.hide() }
    else { DispatchQueue.main.async { controlOverlay?.hide() } }
}

func activeOverlayID() -> Int? {
    guard let panel = controlOverlay, panel.isVisible else { return nil }
    return panel.windowNumber
}

// MARK: - Capture indicator

/// How long one input keeps the badge; also the longest it outlives a helper that stops serving.
let indicatorHoldSeconds = 10.0

func logIndicator(_ message: String) {
    logLine("capture indicator \(message)")
}

/// A window the next input lands on, by window-server ID and owning process.
struct IndicatorWindow: Equatable {
    let pid: Int
    let windowID: Int
}

struct OnScreenWindow {
    let pid: Int
    let id: Int
    let layer: Int
    let bounds: CGRect
}

/// On-screen windows, frontmost first (the order `CGWindowListCopyWindowInfo` returns), without
/// the desktop. Rows that lack an owner, an ID or usable bounds are skipped.
func onScreenWindows() -> [OnScreenWindow] {
    let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let rows = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else { return [] }
    return rows.compactMap { row in
        guard let layer = row[kCGWindowLayer as String] as? Int,
              let pid = row[kCGWindowOwnerPID as String] as? Int, pid != Int(getpid()),
              let id = row[kCGWindowNumber as String] as? Int,
              let rawBounds = row[kCGWindowBounds as String] as? [String: Any],
              let bounds = CGRect(dictionaryRepresentation: rawBounds as CFDictionary),
              bounds.width > 0, bounds.height > 0
        else { return nil }
        return OnScreenWindow(pid: pid, id: id, layer: layer, bounds: bounds)
    }
}

/// The window a pointer event at `point` (CG global coordinates) lands on: the frontmost window
/// containing it, and only when that is a normal (layer 0) window. A menu, popup or system UI on
/// top takes the click, so nothing is marked rather than the window behind it.
func indicatorWindow(atPoint point: CGPoint) -> IndicatorWindow? {
    guard let top = onScreenWindows().first(where: { $0.bounds.contains(point) }), top.layer == 0
    else { return nil }
    return IndicatorWindow(pid: top.pid, windowID: top.id)
}

/// The frontmost normal on-screen window of `pid`, where its keystrokes land.
func indicatorWindow(frontmostPid pid: Int) -> IndicatorWindow? {
    guard let top = onScreenWindows().first(where: { $0.pid == pid && $0.layer == 0 }) else { return nil }
    return IndicatorWindow(pid: top.pid, windowID: top.id)
}

/// Whether window-server bounds and an accessibility frame are equal: both are logical points with a
/// top-left origin, so for the same window they agree to rounding.
func sameWindowFrame(_ bounds: CGRect, _ frame: CGRect) -> Bool {
    let tolerance = 1.0
    return abs(bounds.minX - frame.minX) <= tolerance && abs(bounds.minY - frame.minY) <= tolerance
        && abs(bounds.width - frame.width) <= tolerance && abs(bounds.height - frame.height) <= tolerance
}

/// The normal on-screen window of `pid` whose bounds equal an accessibility window frame. Not exactly
/// one match means the window cannot be established, and nothing is marked.
func indicatorWindow(axFrame frame: CGRect, pid: Int) -> IndicatorWindow? {
    let matches = onScreenWindows().filter {
        $0.pid == pid && $0.layer == 0 && sameWindowFrame($0.bounds, frame)
    }
    guard matches.count == 1 else { return nil }
    return IndicatorWindow(pid: matches[0].pid, windowID: matches[0].id)
}

/// The window the input request `method` is about to land on, or nil when that is not
/// established. `focus_app` produces no input, and `ax_act` resolves its window from the element
/// inside `axAct`, so neither is decided here.
func indicatorWindow(forInput method: String, _ req: [String: Any]) -> IndicatorWindow? {
    func point(_ xKey: String, _ yKey: String) -> CGPoint? {
        guard let x = try? inputNumber(req, xKey), let y = try? inputNumber(req, yKey) else { return nil }
        return CGPoint(x: x, y: y)
    }
    switch method {
    case "click", "move", "scroll":
        return point("x", "y").flatMap { indicatorWindow(atPoint: $0) }
    case "drag":
        return point("start_x", "start_y").flatMap { indicatorWindow(atPoint: $0) }
    case "mouse_down":
        // Without a position the press lands where the pointer is; a half-given or invalid one
        // marks nothing, because the press will be refused.
        if req["x"] == nil && req["y"] == nil { return liveCursorPosition().flatMap { indicatorWindow(atPoint: $0) } }
        return point("x", "y").flatMap { indicatorWindow(atPoint: $0) }
    case "type", "key":
        refreshAppKit()
        return NSWorkspace.shared.frontmostApplication
            .flatMap { indicatorWindow(frontmostPid: Int($0.processIdentifier)) }
    default:
        return nil
    }
}

/// Receives the indicator stream's frames and discards them: the stream exists only so macOS
/// draws its "this window is being captured" badge on the window being operated.
final class IndicatorSink: NSObject, SCStreamOutput, SCStreamDelegate {
    /// Runs on the frame queue when the system ends the stream (window closed, grant revoked).
    var onSystemStop: ((SCStream, Error) -> Void)?
    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {}
    func stream(_ stream: SCStream, didStopWithError error: Error) { onSystemStop?(stream, error) }
}

/// At most one 64x64, 1 fps stream of the window an input just landed on, kept alive by a lease.
///
/// `hold` runs on the socket thread in front of an input, so it never waits on ScreenCaptureKit:
/// it records the lease and the window query and stream start run on `queue` through their
/// completion handlers. A lease carries a generation. Whatever finishes later (the window
/// query, the start) acts only while its generation is still the current lease, and a start that
/// finishes for a replaced, stopped or expired lease stops its stream at once. Every read or
/// write of `lease` is under `lock`, which is held only for that bookkeeping.
final class CaptureIndicator {
    private struct Lease {
        let pid: Int
        let windowID: Int
        let generation: Int
        let timer: DispatchSourceTimer
        /// On the timer's own clock: the timer fires once, and a wall clock set back in the meantime
        /// would call that one fire early and leave the stream up.
        var deadline: DispatchTime
        /// nil while the start is still in flight.
        var running: (stream: SCStream, sink: IndicatorSink)?
    }

    private let lock = NSLock()
    private let queue = DispatchQueue(label: "meiva.capture-indicator")
    private var lease: Lease?
    private var generation = 0

    /// Keep an indicator on `window` for `seconds` more. The same window only extends the
    /// expiry (never shortens it); another window stops the old stream first. A failure to show
    /// the badge is one stderr line: it never fails or delays the input.
    func hold(_ window: IndicatorWindow, seconds: Double) {
        guard CGPreflightScreenCaptureAccess() else {
            logIndicator("not shown: Screen Recording grant missing")
            return
        }
        lock.lock(); defer { lock.unlock() }
        let deadline = DispatchTime.now() + seconds
        if var current = lease, current.pid == window.pid, current.windowID == window.windowID {
            if deadline > current.deadline {
                current.deadline = deadline
                current.timer.schedule(deadline: deadline)
                lease = current
            }
            return
        }
        _ = stopLocked()
        generation += 1
        let ticket = generation
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.setEventHandler { [weak self] in self?.expire(ticket) }
        timer.schedule(deadline: deadline)
        timer.resume()
        lease = Lease(pid: window.pid, windowID: window.windowID, generation: ticket,
                      timer: timer, deadline: deadline, running: nil)
        queue.async { [weak self] in self?.begin(window, ticket) }
    }

    /// Stop the stream now, or cancel a start still in flight. True when there was a lease.
    func stop() -> Bool {
        lock.lock(); defer { lock.unlock() }
        return stopLocked()
    }

    private func isCurrent(_ ticket: Int) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return lease?.generation == ticket
    }

    /// Drop the lease for `ticket` (a failed start) and say why. A newer lease is untouched.
    private func abandon(_ ticket: Int, _ reason: String) {
        lock.lock()
        if let current = lease, current.generation == ticket {
            current.timer.cancel()
            lease = nil
        }
        lock.unlock()
        logIndicator("not shown: \(reason)")
    }

    private func begin(_ window: IndicatorWindow, _ ticket: Int) {
        SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: false) { [weak self] content, error in
            guard let self = self, self.isCurrent(ticket) else { return }
            guard let content = content else {
                self.abandon(ticket, "window list unavailable: \(error?.localizedDescription ?? "no content")")
                return
            }
            let target: SCWindow
            do { target = try ownedWindow(in: content, id: window.windowID, pid: window.pid) }
            catch { self.abandon(ticket, "\(error)"); return }
            // A bare command-line process has no WindowServer connection until something asks for one;
            // the serve loop already has it, and this keeps the stream start independent of that.
            _ = CGMainDisplayID()
            let configuration = SCStreamConfiguration()
            configuration.width = 64
            configuration.height = 64
            configuration.minimumFrameInterval = CMTime(value: 1, timescale: 1)
            configuration.showsCursor = false
            let sink = IndicatorSink()
            let stream = SCStream(filter: SCContentFilter(desktopIndependentWindow: target),
                                  configuration: configuration, delegate: sink)
            sink.onSystemStop = { [weak self] stopped, error in self?.systemStopped(stopped, error) }
            do { try stream.addStreamOutput(sink, type: .screen, sampleHandlerQueue: self.queue) }
            catch { self.abandon(ticket, "stream output failed: \(error.localizedDescription)"); return }
            stream.startCapture { [weak self] error in
                self?.started(ticket, stream, sink, error)
            }
        }
    }

    private func started(_ ticket: Int, _ stream: SCStream, _ sink: IndicatorSink, _ error: Error?) {
        if let error = error {
            abandon(ticket, "stream did not start: \(error.localizedDescription)")
            return
        }
        lock.lock(); defer { lock.unlock() }
        guard var current = lease, current.generation == ticket else {
            // Replaced, stopped or expired while starting: the late stream must not stay up.
            stopStream(stream)
            return
        }
        current.running = (stream, sink)
        lease = current
    }

    private func stopStream(_ stream: SCStream) {
        stream.stopCapture { error in
            if let error = error { logIndicator("stream did not stop cleanly: \(error.localizedDescription)") }
        }
    }

    private func stopLocked() -> Bool {
        guard let current = lease else { return false }
        lease = nil
        current.timer.cancel()
        if let running = current.running { stopStream(running.stream) }
        return true
    }

    /// Timer handler. A fire left over from before an extension is ignored: only the current
    /// lease, past its current deadline, is stopped.
    private func expire(_ ticket: Int) {
        lock.lock(); defer { lock.unlock() }
        guard let current = lease, current.generation == ticket, DispatchTime.now() >= current.deadline else { return }
        _ = stopLocked()
    }

    private func systemStopped(_ stream: SCStream, _ error: Error) {
        lock.lock(); defer { lock.unlock() }
        guard let current = lease, current.running?.stream === stream else { return }
        lease = nil
        current.timer.cancel()
        logIndicator("stream ended by the system: \(error.localizedDescription)")
    }
}

let captureIndicator = CaptureIndicator()

/// Mark the window `method`'s input is about to land on. Called after the fail-safe check and
/// before the input is posted; it returns without waiting for the badge.
func holdIndicatorForInput(_ method: String, _ req: [String: Any]) {
    if let window = indicatorWindow(forInput: method, req) {
        captureIndicator.hold(window, seconds: indicatorHoldSeconds)
    }
}

/// Mark the window an accessibility element action is about to act in, found by its frame.
func holdIndicator(axWindowFrame frame: CGRect?, pid: Int) {
    if let frame = frame, let window = indicatorWindow(axFrame: frame, pid: pid) {
        captureIndicator.hold(window, seconds: indicatorHoldSeconds)
    }
}

/// `indicator_stop`: stop the stream now; a no-op when none is running.
func indicatorStop(_ req: [String: Any]) throws -> [String: Any] {
    try rejectUnknownFields(req, allowed: [])
    return ["stopped": stopCaptureIndicator()]
}

/// Stop the stream if one runs. Also the fail-safe's hook: the badge must disappear when the
/// user stops Meiva, before the refusal is reported.
@discardableResult
func stopCaptureIndicator() -> Bool {
    return captureIndicator.stop()
}
