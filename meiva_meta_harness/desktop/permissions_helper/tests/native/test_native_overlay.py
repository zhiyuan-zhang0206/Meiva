from __future__ import annotations

from pathlib import Path

import pytest

from base.host.proc import run_bounded

from ..support import NO_CHILDREN, between, helper_source, request_fields


def _swift(tmp_path: Path, source: str) -> None:
    program = tmp_path / "overlay.swift"
    _ = program.write_text(source)
    result = run_bounded(["swift", str(program)], timeout=90, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "passed"


@pytest.mark.requires_host("darwin")
def test_overlay_panel_validation_renewal_and_expiry(tmp_path: Path) -> None:
    checks = r"""
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let valid: [String: Any] = ["label": "  Editor  ", "ttl_seconds": 1]
for fields: [String: Any] in [
    ["label": " \n "], ["label": false], ["label": String(repeating: "x", count: 161)],
    ["ttl_seconds": 0.99], ["ttl_seconds": 3601], ["ttl_seconds": true],
    ["ttl_seconds": "1"], ["ttl_seconds": Double.nan], ["ttl_seconds": Double.infinity],
    ["scope": "other"], ["scope": NSNull()], ["scope": 2], ["unexpected": 1]
] {
    do { _ = try overlayShow(valid.merging(fields) { $1 }); fatalError("bad field accepted") }
    catch OpError.bad { }
}
for key in valid.keys {
    do { _ = try overlayShow(valid.filter { $0.key != key }); fatalError("missing field accepted") }
    catch OpError.bad { }
}
let first = try overlayShow(valid)
let panel = app.windows.compactMap { $0 as? ControlOverlay }.first!
precondition(first["shown"] as? Bool == true && first["window_id"] as? Int == panel.windowNumber)
precondition(panel.windowNumber > 0 && panel.isVisible && panel.ignoresMouseEvents)
precondition(!panel.canBecomeKey && !panel.canBecomeMain && !panel.isKeyWindow)
precondition(!panel.isOpaque && !panel.hasShadow && !panel.hidesOnDeactivate)
precondition(panel.styleMask.contains(.nonactivatingPanel) && panel.sharingType != .none)
precondition(panel.frame == NSScreen.screens.first!.frame)
let view = panel.contentView as! OverlayView
precondition(view.label == "Editor")
let orange = OverlayView.orange.usingColorSpace(.sRGB)!
let rgb = [orange.redComponent, orange.greenComponent, orange.blueComponent]
precondition(rgb.map { Int(($0 * 255).rounded()) } == [237, 135, 85])
let second = try overlayShow(["label": "Viewer", "scope": "app", "ttl_seconds": 3600])
precondition(second["expires_in"] as? Double == 3600 && view.label == "Viewer")
precondition(second["window_id"] as? Int == panel.windowNumber)
RunLoop.main.run(until: Date(timeIntervalSinceNow: 1.1))
precondition(panel.isVisible, "old watchdog cancelled the renewal")
do { _ = try overlayHide(["unexpected": 0]); fatalError("hide accepted a field") }
catch OpError.bad { }
let hidden = try overlayHide([:])
let again = try overlayHide([:])
precondition(hidden["hidden"] as? Bool == true && again["hidden"] as? Bool == false)
precondition(!panel.isVisible)
_ = try overlayShow(valid)
RunLoop.main.run(until: Date(timeIntervalSinceNow: 1.2))
precondition(!panel.isVisible)
_ = try overlayShow(valid)
DispatchQueue.global().async { stopControlOverlay() }
RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.2))
precondition(!panel.isVisible)
print("passed")
"""
    _swift(
        tmp_path,
        "import AppKit\nenum OpError: Error { case bad(String) }\n"
        + request_fields()
        + between(
            helper_source("Indicator.swift"),
            "// MARK: - Control overlay",
            "// MARK: - Capture indicator",
        )
        + checks,
    )


@pytest.mark.requires_host("darwin")
def test_automation_pumps_main_callbacks_without_dispatching_a_second_request(
    tmp_path: Path,
) -> None:
    checks = r"""
var active = false
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
DispatchQueue.global().async {
    DispatchQueue.concurrentPerform(iterations: 8) { _ in
        let reply = automationQueue.run {
            precondition(Thread.isMainThread && !active)
            active = true
            let value: Int = try! captureCallback { done in
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.02) { done(42, nil) }
            }
            active = false
            return ["value": value]
        }
        precondition(reply["value"] as? Int == 42)
    }
    print("passed")
    exit(0)
}
app.run()
"""
    _swift(
        tmp_path,
        "import AppKit\nenum OpError: Error { case bad(String) }\n"
        + between(
            helper_source("Capture.swift"),
            "private func captureCallback",
            "// MARK: - Region capture",
        )
        + between(
            helper_source("Server.swift"), "final class AutomationQueue", "func dispatchRouted("
        )
        + checks,
    )


@pytest.mark.requires_host("darwin")
def test_filtered_capture_tiles_and_mixed_scale_png(tmp_path: Path) -> None:
    source = helper_source("Capture.swift")
    harness = r"""
import AppKit
enum OpError: Error { case bad(String) }
let main = CGRect(x: 0, y: 0, width: 200, height: 100)
let left = CGRect(x: -200, y: -50, width: 200, height: 100)
func CGDisplayBounds(_ id: CGDirectDisplayID) -> CGRect { id == 1 ? main : left }
func CGPreflightScreenCaptureAccess() -> Bool { true }
func activeOverlayID() -> Int? { 42 }
struct SCDisplay {
    let displayID: CGDirectDisplayID
    let frame: CGRect
}
struct SCWindow { let windowID: UInt32 }
var windows = [SCWindow(windowID: 80), SCWindow(windowID: 42)]
class SCShareableContent {
    let displays = [SCDisplay(displayID: 1, frame: main), SCDisplay(displayID: 2, frame: left)]
    let windows: [SCWindow]
    init(_ list: [SCWindow]) { windows = list }
    static func getExcludingDesktopWindows(_ exclude: Bool, onScreenWindowsOnly: Bool,
            completionHandler: @escaping (SCShareableContent?, Error?) -> Void) {
        precondition(!exclude && !onScreenWindowsOnly)
        completionHandler(SCShareableContent(windowsForCapture()), nil)
    }
}
func windowsForCapture() -> [SCWindow] { windows }
class SCContentFilter {
    let pointPixelScale: Float
    init(display: SCDisplay, excludingWindows excluded: [SCWindow]) {
        precondition(excluded.map { $0.windowID } == [42])
        pointPixelScale = display.displayID == 1 ? 2 : 1
    }
}
class SCStreamConfiguration {
    var width = 0
    var height = 0
    var sourceRect = CGRect.null
    var showsCursor = true
}
var sampled: [CGRect] = []
class SCScreenshotManager {
    static func captureImage(contentFilter filter: SCContentFilter, configuration config: SCStreamConfiguration,
                             completionHandler: @escaping (CGImage?, Error?) -> Void) {
        sampled.append(config.sourceRect)
        let scale = CGFloat(filter.pointPixelScale)
        precondition(!config.showsCursor)
        precondition(config.width == Int(config.sourceRect.width * scale))
        precondition(config.height == Int(config.sourceRect.height * scale))
        let context = CGContext(data: nil, width: config.width, height: config.height, bitsPerComponent: 8,
            bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        context.setFillColor((scale == 1 ? NSColor.red : NSColor.blue).cgColor)
        context.fill(CGRect(x: 0, y: 0, width: config.width, height: config.height))
        completionHandler(context.makeImage(), nil)
    }
}
"""
    checks = r"""
let path = CommandLine.arguments[0] + ".png"
func capture(_ x: Int, _ y: Int, _ w: Int, _ h: Int) throws -> NSBitmapImageRep {
    sampled = []
    let result = try screencaptureRegion(["x": x, "y": y, "w": w, "h": h, "path": path])
    let png = try Data(contentsOf: URL(fileURLWithPath: path))
    precondition(result["path"] as? String == path && result["bytes"] as? Int == png.count)
    try FileManager.default.removeItem(atPath: path)
    return NSBitmapImageRep(data: png)!
}
let retina = try capture(5, 9, 20, 15)
precondition(retina.pixelsWide == 40 && retina.pixelsHigh == 30)
precondition(sampled == [CGRect(x: 5, y: 9, width: 20, height: 15)])
let external = try capture(-150, -40, 10, 20)
precondition(external.pixelsWide == 10 && external.pixelsHigh == 20)
precondition(sampled == [CGRect(x: 50, y: 10, width: 10, height: 20)])
let mixed = try capture(-20, -10, 50, 40)
precondition(mixed.pixelsWide == 100 && mixed.pixelsHigh == 80)
precondition(sampled == [CGRect(x: 0, y: 0, width: 30, height: 30),
                         CGRect(x: 180, y: 40, width: 20, height: 40)])
precondition(mixed.colorAt(x: 10, y: 10)!.redComponent > 0.95)
precondition(mixed.colorAt(x: 60, y: 10)!.alphaComponent == 0)
precondition(mixed.colorAt(x: 60, y: 60)!.blueComponent > 0.95)
let clipped = try capture(-205, -55, 15, 15)
precondition(clipped.pixelsWide == 10 && clipped.pixelsHigh == 10)
for w in [0, -1, 10] {
    do { _ = try capture(300, 0, w, 10); fatalError("empty region accepted") }
    catch OpError.bad { }
    precondition(sampled.isEmpty)
}
windows = [SCWindow(windowID: 80)]
do { _ = try capture(0, 0, 10, 10); fatalError("missing overlay captured") }
catch OpError.bad { }
precondition(sampled.isEmpty && !FileManager.default.fileExists(atPath: path))
print("passed")
"""
    _swift(
        tmp_path,
        harness
        + NO_CHILDREN
        + between(source, "private func captureCallback", "// MARK: - Window capture")
        + checks,
    )
