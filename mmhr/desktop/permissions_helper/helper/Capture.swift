// Screenshots: a screen region, or one window by window-server ID.

import AppKit
import ScreenCaptureKit

/// Pump the main run loop while ScreenCaptureKit completes its asynchronous callback.
private func captureCallback<T>(_ start: (@escaping (T?, Error?) -> Void) -> Void) throws -> T {
    let lock = NSLock()
    var finished = false
    var result: T?
    var failure: Error?
    start { value, error in
        lock.lock()
        result = value; failure = error; finished = true
        lock.unlock()
    }
    let deadline = Date(timeIntervalSinceNow: 5)
    while Date() < deadline {
        lock.lock()
        let done = finished
        let value = result
        let error = failure
        lock.unlock()
        if done {
            if let error = error { throw OpError.bad("window capture failed: \(error.localizedDescription)") }
            guard let value = value else { throw OpError.bad("window capture returned no image or content") }
            return value
        }
        _ = RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.01))
    }
    throw OpError.bad("window capture timed out")
}

// MARK: - Region capture

/// Capture a screen region without the control overlay. Display rectangles
/// are in global top-left points. Sample each intersection
/// in local points at its own backing scale, including displays above or left of main.
@available(macOS 14.0, *)
private func filteredRegion(_ region: CGRect, overlayID: Int) throws -> CGImage {
    let content: SCShareableContent = try captureCallback { completion in
        SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: false, completionHandler: completion)
    }
    guard let overlay = content.windows.first(where: { Int($0.windowID) == overlayID }) else {
        throw OpError.bad("cannot exclude the control overlay from region capture")
    }
    var tiles: [(frame: CGRect, image: CGImage)] = []
    var extent = CGRect.null
    var outputScale: CGFloat = 0
    for display in content.displays {
        let bounds = CGDisplayBounds(display.displayID)
        let frame = region.intersection(bounds)
        if frame.isEmpty { continue }
        guard display.frame == bounds else { throw OpError.bad("display geometry changed during capture") }
        let filter = SCContentFilter(display: display, excludingWindows: [overlay])
        let scale = CGFloat(filter.pointPixelScale)
        guard scale.isFinite, scale > 0 else { throw OpError.bad("invalid display scale") }
        let configuration = SCStreamConfiguration()
        configuration.sourceRect = frame.offsetBy(dx: -bounds.minX, dy: -bounds.minY)
        configuration.width = Int((frame.width * scale).rounded())
        configuration.height = Int((frame.height * scale).rounded())
        configuration.showsCursor = false
        let image: CGImage = try captureCallback { completion in
            SCScreenshotManager.captureImage(contentFilter: filter, configuration: configuration,
                                             completionHandler: completion)
        }
        tiles.append((frame, image))
        extent = extent.union(frame)
        outputScale = max(outputScale, scale)
    }
    guard let first = tiles.first else { throw OpError.bad("region does not intersect a display") }
    if tiles.count == 1 { return first.image }

    // A PNG has one coordinate scale. Preserve the densest tile, clip to the
    // visible extent, and leave gaps between displays transparent.
    guard let context = CGContext(data: nil, width: Int((extent.width * outputScale).rounded()),
                                  height: Int((extent.height * outputScale).rounded()), bitsPerComponent: 8,
                                  bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)
    else { throw OpError.bad("could not allocate region image") }
    context.scaleBy(x: outputScale, y: outputScale)
    for (frame, image) in tiles {
        // A bitmap context's origin is at the bottom left.
        context.draw(image, in: CGRect(x: frame.minX - extent.minX, y: extent.maxY - frame.maxY,
                                       width: frame.width, height: frame.height))
    }
    guard let image = context.makeImage() else { throw OpError.bad("could not compose region image") }
    return image
}

/// The system tool inherits this helper's grant but cannot exclude the panel. It gets 15 s, half of
/// what a client waits for a reply: every other request waits behind this one. It is then ended, by
/// force if need be, before the failure is reported, so that it does not write the file afterwards.
func screencaptureRegion(_ req: [String: Any]) throws -> [String: Any] {
    guard let x = req["x"] as? Int, let y = req["y"] as? Int,
          let w = req["w"] as? Int, let h = req["h"] as? Int,
          let path = req["path"] as? String
    else { throw OpError.bad("screencapture_region needs int x,y,w,h and string path") }

    guard CGPreflightScreenCaptureAccess() else {
        throw OpError.bad("Screen Recording grant missing for region capture")
    }
    guard w > 0, h > 0 else { throw OpError.bad("region dimensions must be positive") }
    if let id = activeOverlayID() {
        guard #available(macOS 14.0, *) else {
            throw OpError.bad("region capture with a control overlay requires macOS 14 or later")
        }
        let image = try filteredRegion(CGRect(x: x, y: y, width: w, height: h), overlayID: id)
        let bitmap = NSBitmapImageRep(cgImage: image)
        guard let png = bitmap.representation(using: .png, properties: [:])
        else { throw OpError.bad("could not encode region PNG") }
        try png.write(to: URL(fileURLWithPath: path), options: .atomic)
        return ["path": path, "bytes": png.count]
    }
    let tool = try spawnDetachedChild(
        argv: ["/usr/sbin/screencapture", "-x", "-R\(x),\(y),\(w),\(h)", path],
        environment: ProcessInfo.processInfo.environment, cwd: FileManager.default.currentDirectoryPath,
        stdoutPath: "/dev/null", stderrPath: "/dev/stderr"
    )
    guard let status = try waitOrStop(tool, seconds: 15) else {
        throw OpError.bad("screencapture did not finish in time")
    }
    // Darwin's wait status macros are unavailable to Swift.
    let signal = status & 0x7f, code = (status >> 8) & 0xff
    if signal != 0 { throw OpError.bad("screencapture was ended by signal \(signal)") }
    if code != 0 { throw OpError.bad("screencapture exited \(code)") }
    let size = (try? FileManager.default.attributesOfItem(atPath: path)[.size] as? Int) ?? nil
    return ["path": path, "bytes": size ?? -1]
}

/// Wait for `child`, which nobody else waits for, and return its wait status. One that has not ended
/// after `seconds` is asked to end and, a second later, killed; the answer is then nil.
///
/// Only `waitpid` says that it has ended, and only that frees its pid. Each signal follows a look that
/// found the child not reaped, so it cannot reach another process.
private func waitOrStop(_ child: pid_t, seconds: Double) throws -> Int32? {
    func ended(within seconds: Double) throws -> Int32? {
        let deadline = DispatchTime.now() + seconds
        var status: Int32 = 0
        while true {
            let reaped = waitpid(child, &status, WNOHANG)
            if reaped == child { return status }
            if reaped < 0 && errno != EINTR {
                throw OpError.bad("could not wait for child \(child): \(String(cString: strerror(errno)))")
            }
            if DispatchTime.now() >= deadline { return nil }
            usleep(5_000)
        }
    }
    if let status = try ended(within: seconds) { return status }
    for signal in [SIGTERM, SIGKILL] {
        kill(child, signal)
        if try ended(within: 1) != nil { return nil }
    }
    // It is stuck in the kernel, where even SIGKILL has to wait. Reap it whenever it ends.
    Thread.detachNewThread {
        while waitpid(child, nil, 0) < 0 && errno == EINTR { }
    }
    return nil
}

// MARK: - Window capture

@available(macOS 14.0, *)
private func capturedWindow(_ req: [String: Any]) throws -> [String: Any] {
    let pid = try inputInteger(req, "pid", lower: 1, upper: Int(Int32.max))
    let id = try inputInteger(req, "window_id", lower: 1, upper: Int(UInt32.max))
    guard let path = req["path"] as? String else { throw OpError.bad("window capture needs string path") }
    guard CGPreflightScreenCaptureAccess() else { throw OpError.bad("Screen Recording grant missing for window capture") }
    let content: SCShareableContent = try captureCallback { completion in
        SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: false, completionHandler: completion)
    }
    let window = try ownedWindow(in: content, id: id, pid: pid)
    let filter = SCContentFilter(desktopIndependentWindow: window)
    let rect = filter.contentRect
    let scale = Double(filter.pointPixelScale)
    guard rect.width > 0, rect.height > 0, scale.isFinite, scale > 0 else {
        throw OpError.bad("window target has no capturable geometry")
    }
    let configuration = SCStreamConfiguration()
    configuration.width = Int((rect.width * scale).rounded())
    configuration.height = Int((rect.height * scale).rounded())
    configuration.showsCursor = false
    configuration.ignoreShadowsSingleWindow = true
    let image: CGImage = try captureCallback { completion in
        SCScreenshotManager.captureImage(contentFilter: filter, configuration: configuration, completionHandler: completion)
    }
    // Re-resolve ownership and geometry after capture; moving/recycled windows require a new observation.
    let latest: SCShareableContent = try captureCallback { completion in
        SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: false, completionHandler: completion)
    }
    guard let fresh = latest.windows.first(where: { Int($0.windowID) == id }),
          Int(fresh.owningApplication?.processID ?? 0) == pid, fresh.frame == window.frame
    else { throw OpError.bad("window identity or geometry changed during capture") }
    let bitmap = NSBitmapImageRep(cgImage: image)
    guard let png = bitmap.representation(using: .png, properties: [:]) else { throw OpError.bad("could not encode window PNG") }
    try png.write(to: URL(fileURLWithPath: path), options: .atomic)
    return ["path": path, "bytes": png.count, "width": image.width, "height": image.height,
            "origin": ["x": rect.minX, "y": rect.minY], "scale": scale]
}

func screencaptureWindow(_ req: [String: Any]) throws -> [String: Any] {
    guard #available(macOS 14.0, *) else { throw OpError.bad("window capture requires macOS 14 or later") }
    return try capturedWindow(req)
}
