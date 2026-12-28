// The daemon: method dispatch, the single-instance guard, and the owner-only Unix socket it serves.

import AppKit
import Darwin

// MARK: - Dispatch

func dispatch(_ req: [String: Any]) -> [String: Any] {
    let id = req["id"]
    let method = req["method"] as? String ?? ""
    // Methods that change desktop state; each is refused while the corner fail-safe holds.
    let cornerFailsafeMethods: Set<String> = [
        "click", "drag", "move", "focus_app", "type", "key", "scroll", "ax_act", "clipboard_write",
        "mouse_down", "mouse_up", "bg_click", "bg_type", "bg_key",
    ]
    // Background input is absent: it marks the window it was given, which need not be the one on top.
    let indicatorInputMethods: Set<String> = ["click", "drag", "move", "scroll", "type", "key", "mouse_down"]
    let axGatedMethods: Set<String> = ["click", "drag", "move", "focus_app", "type", "key", "scroll", "mouse_down", "mouse_up", "ax_window_info", "ax_tree", "ax_act",
                                      "bg_click", "bg_type", "bg_key"]
    // Mouse calls report a hold the helper ended by itself, once, in their result.
    let heldAwareMethods: Set<String> = ["click", "drag", "move", "scroll", "mouse_down", "mouse_up"]
    if axGatedMethods.contains(method) && !axTrustedOrPrompt() {
        return ["id": id as Any, "ok": false, "error": axGrantError]
    }
    do {
        // Observation stays available; only methods that change the desktop are stoppable.
        if cornerFailsafeMethods.contains(method) { try cornerFailsafe() }
        // The window this input lands on gets the system capture badge. After the fail-safe so a
        // stopped action shows nothing, before the input and without waiting for the badge.
        if indicatorInputMethods.contains(method) { holdIndicatorForInput(method, req) }
        let result: Any
        switch method {
        case "ping":
            result = ["pong": true, "pid": Int(getpid()),
                      "ax_tree_v1": true, "ax_act_v1": true, "ax_act_v2": true, "ax_target_v1": true, "native_input_v1": true, "corner_failsafe_v1": true, "capture_indicator_v1": true, "clipboard_v1": true, "mouse_hold_v1": true, "request_grants_v1": true,
                      "control_overlay_v1": true, "ax_pid_tables_v1": true, "bg_input_v1": true,
                      "preflight_screen": CGPreflightScreenCaptureAccess(),
                      "ax_trusted": AXIsProcessTrusted()]
        case "request_grants": result = try requestGrants(req)
        case "list_apps": result = listApps()
        case "list_windows": result = try listWindows(req)
        case "focus_app": result = try focusApp(req)
        case "screencapture_window": result = try screencaptureWindow(req)
        case "screencapture_region": result = try screencaptureRegion(req)
        case "click": result = try click(req)
        case "drag": result = try drag(req)
        case "type": result = try typeText(req)
        case "key": result = try key(req)
        case "scroll": result = try scroll(req)
        case "move": result = try mouseMove(req)
        case "mouse_down": result = try mouseDown(req)
        case "mouse_up": result = try mouseUp(req)
        case "mouse_release_all": result = try mouseReleaseAll(req)
        case "cursor_position": result = try cursorPosition()
        case "ax_window_info": result = try axWindowInfo(req)
        case "ax_tree": result = try axTree(req)
        case "ax_act": result = try axAct(req)
        case "bg_click": result = try bgClick(req)
        case "bg_type": result = try bgType(req)
        case "bg_key": result = try bgKey(req)
        case "clipboard_read": result = try clipboardRead(req)
        case "clipboard_write": result = try clipboardWrite(req)
        case "overlay_show": result = try overlayShow(req)
        case "overlay_hide": result = try overlayHide(req)
        case "indicator_stop": result = try indicatorStop(req)
        case "window_info": result = try windowInfo(req)
        case "session_info": result = sessionInfo()
        case "screen_size": result = try screenSize(req)
        case "frontmost_app": result = frontmostApp()
        case "spawn": result = try spawnProcess(req)
        case "session_list": result = try sessionList(req)
        case "session_has": result = try sessionHas(req)
        case "signal": result = try signalSession(req)
        default:
            return ["id": id as Any, "ok": false, "error": "unknown method: \(method)"]
        }
        if heldAwareMethods.contains(method), var reply = result as? [String: Any] {
            let notices = takeHeldNotices()
            if !notices.isEmpty { reply["auto_released"] = notices }
            return ["id": id as Any, "ok": true, "result": reply]
        }
        return ["id": id as Any, "ok": true, "result": result]
    } catch let abort as UserAbort {
        // The user stopped Meiva: the capture badge goes before the refusal is reported, and a
        // button Meiva holds comes up under the parked pointer.
        stopCaptureIndicator()
        stopControlOverlay()
        releaseHeldMouseForStop(at: abort.position)
        return ["id": id as Any, "ok": false, "error": userAbortMessage, "error_code": "user_abort"]
    } catch let refused as BackgroundRefused {
        return ["id": id as Any, "ok": false, "error": "background_refused/\(refused.reason): \(refused.hint)",
                "error_code": "background_refused"]
    } catch let OpError.bad(msg) {
        return ["id": id as Any, "ok": false, "error": msg]
    } catch {
        return ["id": id as Any, "ok": false, "error": "\(error)"]
    }
}

// MARK: - Single-instance guard

/// Held for the process lifetime. `flock` belongs to the kernel, so it is released
/// when this process exits for any reason; a stale file never blocks a real restart.
private var instanceLockFD: Int32 = -1

/// Claim `<socket>.lock` before touching the socket path.
///
/// The socket path is the one resource a second helper can destroy: `serve()` must
/// `unlink` the stale file before `bind`, so a second launch rewrites the path while
/// the live daemon keeps serving a now-orphaned fd -- every later connect fails with
/// ECONNREFUSED until the machine restarts. A stray `--check` run
/// inherited `MEIVA_PERMISSIONS_HELPER_SOCKET`, lived 10 ms, and took the desktop
/// surface of the whole machine down that way.
func claimInstanceLock(socketPath: String) -> Bool {
    let lockPath = socketPath + ".lock"
    let fd = open(lockPath, O_RDWR | O_CREAT | O_CLOEXEC, 0o600)
    guard fd >= 0 else {
        logLine("cannot open instance lock \(lockPath)")
        return false
    }
    guard flock(fd, LOCK_EX | LOCK_NB) == 0 else {
        close(fd)
        return false
    }
    ftruncate(fd, 0)
    let pid = "\(getpid())\n"
    _ = pid.withCString { write(fd, $0, strlen($0)) }
    instanceLockFD = fd
    return true
}

/// True when something accepts connections on `path`. A leftover socket file whose
/// owner died refuses the connect, so this never mistakes a corpse for a live daemon.
func listenerExists(at path: String) -> Bool {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    if fd < 0 { return false }
    defer { close(fd) }
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8)
    guard bytes.count < MemoryLayout.size(ofValue: addr.sun_path) else { return false }
    withUnsafeMutablePointer(to: &addr.sun_path) { p in
        p.withMemoryRebound(to: UInt8.self, capacity: bytes.count) { dst in
            for (i, b) in bytes.enumerated() { dst[i] = b }
        }
    }
    let len = socklen_t(MemoryLayout<sockaddr_un>.size)
    let rc = withUnsafePointer(to: &addr) { ptr in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, len) }
    }
    return rc == 0
}

// MARK: - Socket server

func setCloseOnExec(_ fd: Int32, _ enabled: Bool) -> Bool {
    let flags = fcntl(fd, F_GETFD)
    guard flags >= 0 else { return false }
    let updated = enabled ? flags | FD_CLOEXEC : flags & ~FD_CLOEXEC
    return fcntl(fd, F_SETFD, updated) == 0
}

func reportResponsiblePID() {
    typealias ProcPIDInfo = @convention(c) (
        pid_t, Int32, UInt64, UnsafeMutableRawPointer?, Int32
    ) -> Int32
    typealias ResponsiblePID = @convention(c) (pid_t) -> pid_t

    let symbols = UnsafeMutableRawPointer(bitPattern: -2)  // RTLD_DEFAULT on Darwin.
    guard let procPIDInfoSymbol = dlsym(symbols, "proc_pidinfo") else {
        logLine("responsible-probe unsupported")
        return
    }

    let ownPID = getpid()
    var responsiblePID: pid_t = 0
    let procPIDResponsible: Int32 = 2
    let procPIDInfo = unsafeBitCast(procPIDInfoSymbol, to: ProcPIDInfo.self)
    let bytes = withUnsafeMutablePointer(to: &responsiblePID) { pointer in
        procPIDInfo(
            ownPID,
            procPIDResponsible,
            0,
            UnsafeMutableRawPointer(pointer),
            Int32(MemoryLayout<pid_t>.size)
        )
    }

    // Older SDKs expose flavor 2 as PROC_PIDTASKALLINFO. Keep the startup probe
    // useful there through the long-standing private responsibility symbol.
    if bytes != MemoryLayout<pid_t>.size || responsiblePID <= 0,
       let fallbackSymbol = dlsym(symbols, "responsibility_get_pid_responsible_for_pid") {
        let responsiblePIDForProcess = unsafeBitCast(fallbackSymbol, to: ResponsiblePID.self)
        responsiblePID = responsiblePIDForProcess(ownPID)
    }
    guard responsiblePID > 0 else {
        logLine("responsible-probe unsupported")
        return
    }
    logLine("responsible_pid=\(responsiblePID) self=\(ownPID)")
}

func socketPath() -> String {
    if let p = ProcessInfo.processInfo.environment["MEIVA_PERMISSIONS_HELPER_SOCKET"] { return p }
    if CommandLine.arguments.count > 1, !CommandLine.arguments[1].hasPrefix("--") {
        return CommandLine.arguments[1]
    }
    // Only the launchd job serves; a Finder double-click carries no socket path.
    logLine("no socket path")
    exit(2)
}

/// Register the helper into the Screen Recording and Accessibility lists so the user
/// grants by flipping a toggle rather than hunting via the "+" button. Both grants go
/// through the once-per-process gates: a granted helper raises nothing, and an unanswered
/// grant costs this process the one dialog the first start spends.
func registerPermissions() {
    _ = screenGrantOrPrompt()
    _ = axTrustedOrPrompt()
}

/// Serve desktop requests only through an owner-only Unix socket. `chmod` locks
/// the socket file to mode 0700, and `getpeereid` admits only this process's
/// uid; same-uid processes remain the documented residual threat surface.
func serve() {
    // A log nobody reads any more must not end the helper: a failed write is an error, not a signal.
    // Sockets say the same for themselves (`acceptLoop`), and children start with the default action.
    signal(SIGPIPE, SIG_IGN)
    let path = socketPath()
    reportResponsiblePID()
    // A second instance must never reach the `unlink` below: rebinding the path
    // orphans the live daemon's listening fd and silently breaks the desktop surface.
    guard claimInstanceLock(socketPath: path) else {
        logLine("another instance owns \(path); refusing to start")
        exit(0)  // exit 0: KeepAlive{SuccessfulExit:false} must not thrash on this
    }
    if listenerExists(at: path) {
        logLine("\(path) is already served; refusing to rebind")
        exit(0)
    }
    adoptChildren(forSocket: path)
    registerPermissions()
    unlink(path)
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    if fd < 0 { perror("socket"); exit(1) }

    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let pathBytes = Array(path.utf8)
    guard pathBytes.count < MemoryLayout.size(ofValue: addr.sun_path) else {
        logLine("socket path too long: \(path)"); exit(1)
    }
    withUnsafeMutablePointer(to: &addr.sun_path) { p in
        p.withMemoryRebound(to: UInt8.self, capacity: pathBytes.count) { dst in
            for (i, b) in pathBytes.enumerated() { dst[i] = b }
        }
    }
    let len = socklen_t(MemoryLayout<sockaddr_un>.size)
    let bindRC = withUnsafePointer(to: &addr) { ptr in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, len) }
    }
    if bindRC < 0 { perror("bind"); exit(1) }
    // This helper holds TCC-granted desktop access, so the socket must be
    // owner-only: a foreign local process must not drive screenshots or clicks.
    // Same-uid processes are the documented residual threat surface.
    if chmod(path, mode_t(0o700)) != 0 { perror("chmod"); exit(1) }
    if listen(fd, 16) < 0 { perror("listen"); exit(1) }
    guard setCloseOnExec(fd, true) else {
        perror("fcntl"); exit(1)
    }
    startChildReaper()
    logLine("listening on \(path)")

    // Accepting and connection IO run off the main thread so one slow command can never
    // starve another connection; the main thread only executes automation work, one item at a time.
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let acceptor = Thread { acceptLoop(listenFD: fd) }
    acceptor.name = "meiva.permissions-helper.accept"
    acceptor.start()
    app.run()
}

final class AutomationQueue {
    private let serial = DispatchQueue(label: "meiva.automation")

    /// Serialize on the connection side. A nested run loop can then service AppKit and
    /// main-queue capture completions, but never another automation request. Run the work
    /// outside the main queue's own drain: libdispatch will not re-enter that queue.
    func run(_ work: @escaping () -> [String: Any]) -> [String: Any] {
        serial.sync {
            let done = DispatchSemaphore(value: 0)
            var result: [String: Any] = [:]
            DispatchQueue.main.async {
                RunLoop.main.perform {
                    result = work()
                    done.signal()
                }
            }
            done.wait()
            return result
        }
    }
}

let automationQueue = AutomationQueue()

func dispatchRouted(_ req: [String: Any]) -> [String: Any] {
    return automationQueue.run { dispatch(req) }
}

func acceptLoop(listenFD fd: Int32) {
    while true {
        let conn = accept(fd, nil, nil)
        if conn < 0 {
            if errno == EINTR || errno == ECONNABORTED { continue }
            perror("accept")
            usleep(100_000)  // a persistent error (e.g. fd exhaustion) must not become a tight CPU spin
            continue
        }
        // A reply to a client that has left must fail, not raise SIGPIPE and end the helper. The option
        // is refused where the client has left already, and then nobody waits for an answer.
        var noSigpipe: Int32 = 1
        guard setCloseOnExec(conn, true),
              setsockopt(conn, SOL_SOCKET, SO_NOSIGPIPE, &noSigpipe, socklen_t(MemoryLayout<Int32>.size)) == 0
        else {
            close(conn)
            continue
        }
        var peerUID: uid_t = 0
        var peerGID: gid_t = 0
        if getpeereid(conn, &peerUID, &peerGID) != 0 || peerUID != getuid() {
            close(conn)
            continue
        }
        let handler = Thread { serveConnection(conn) }
        handler.name = "meiva.permissions-helper.conn"
        handler.start()
    }
}

func serveConnection(_ conn: Int32) {
    while let line = readLine(conn) {
        let req = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any]
        let reply = req.map(dispatchRouted) ?? ["id": NSNull(), "ok": false, "error": "JSON parse error"]
        // Requests the client sent before it left are still in the socket and must not run.
        guard writeJSONLine(conn, reply) else { break }
    }
    close(conn)
}
