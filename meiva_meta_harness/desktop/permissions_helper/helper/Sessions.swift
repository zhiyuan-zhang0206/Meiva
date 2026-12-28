// Detached children the helper spawns for its clients: the durable table that names them, adoption
// after a restart, reaping, and the `spawn`, `session_list`, `session_has` and `signal` operations.

import Darwin
import Foundation

struct Child {
    let pid: pid_t
    let birth: ProcessBirth
    /// True only for children this helper spawned directly. An adopted child is
    /// not our `waitpid` child, so it must never be passed to `waitpid`.
    let direct: Bool
}

/// The kernel's process start time, the second half of a child's identity.
/// PIDs are reused, so a PID alone cannot prove a process is the one we spawned.
struct ProcessBirth: Codable, Equatable {
    let startSec: Int64
    let startUsec: Int64
}

struct ChildRecord: Codable {
    let pid: Int
    let startSec: Int64
    let startUsec: Int64
}

// One ownership boundary covers native spawn/publication, signals, and waitpid
// itself. An exited direct child retains its PID until waitpid reaps it, so a
// signal under this lock cannot race reaping and target a reused foreign PID.
private let childOwnershipLock = NSLock()
private var children: [String: Child] = [:]
private var childTableFile: String?
private var childReaper: DispatchSourceSignal?

func withChildOwnership<T>(_ body: () throws -> T) rethrows -> T {
    childOwnershipLock.lock()
    defer { childOwnershipLock.unlock() }
    return try body()
}

func processBirth(_ pid: pid_t) -> ProcessBirth? {
    guard pid > 0 else { return nil }
    var info = proc_bsdinfo()
    let size = Int32(MemoryLayout<proc_bsdinfo>.size)
    let count = proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size)
    guard count == size, info.pbi_pid == UInt32(pid), info.pbi_uid == geteuid() else { return nil }
    return ProcessBirth(
        startSec: Int64(info.pbi_start_tvsec),
        startUsec: Int64(info.pbi_start_tvusec)
    )
}

func childIsAlive(_ child: Child) -> Bool {
    guard child.pid > 0 else { return false }
    var info = proc_bsdinfo()
    let size = Int32(MemoryLayout<proc_bsdinfo>.size)
    let count = proc_pidinfo(child.pid, PROC_PIDTBSDINFO, 0, &info, size)
    guard count == size, info.pbi_pid == UInt32(child.pid),
          info.pbi_uid == geteuid(), info.pbi_status != UInt32(SZOMB)
    else { return false }
    return Int64(info.pbi_start_tvsec) == child.birth.startSec
        && Int64(info.pbi_start_tvusec) == child.birth.startUsec
}

func birthEpochSeconds(_ birth: ProcessBirth) -> Double {
    Double(birth.startSec) + Double(birth.startUsec) / 1_000_000.0
}

/// The one durable child table, owned by the helper beside its socket. It is
/// deliberately plain: name -> pid + kernel start time. A restart adopts only
/// entries whose process still has the same pid and start time.
enum ChildTable {
    static func path(forSocket socketPath: String) -> String {
        socketPath + ".children.json"
    }

    private static func abandon(_ path: String, _ reason: String) -> [String: Child] {
        FileHandle.standardError.write(
            Data("MeivaPermissionsHelper: \(reason); starting with an empty child table\n".utf8)
        )
        let corruptPath = path + ".corrupt"
        if rename(path, corruptPath) != 0 {
            let renameError = errno
            FileHandle.standardError.write(
                Data("MeivaPermissionsHelper: cannot rename invalid child table to \(corruptPath): \(String(cString: strerror(renameError)))\n".utf8)
            )
        }
        return [:]
    }

    /// Read the child table. A missing table means no adoption. An unreadable,
    /// malformed or invalid table is moved to `<path>.corrupt` and ignored so a
    /// corrupt file never stops the helper from starting and serving.
    static func load(_ path: String) -> [String: Child]? {
        guard FileManager.default.fileExists(atPath: path) else { return nil }
        let data: Data
        do {
            data = try Data(contentsOf: URL(fileURLWithPath: path))
        } catch {
            return abandon(path, "cannot read helper child table: \(error)")
        }
        let records: [String: ChildRecord]
        do {
            records = try JSONDecoder().decode([String: ChildRecord].self, from: data)
        } catch {
            return abandon(path, "helper child table is invalid: \(error)")
        }
        var adopted: [String: Child] = [:]
        for (name, record) in records {
            guard !name.isEmpty, record.pid > 0, record.pid <= Int(Int32.max),
                  record.startSec > 0, record.startUsec >= 0, record.startUsec < 1_000_000
            else {
                return abandon(path, "helper child table entry is invalid: \(name)")
            }
            let child = Child(
                pid: pid_t(record.pid),
                birth: ProcessBirth(startSec: record.startSec, startUsec: record.startUsec),
                direct: false
            )
            if childIsAlive(child) {
                adopted[name] = child
            }
        }
        return adopted
    }
}

private func errorText(_ error: Error) -> String {
    if case OpError.bad(let message) = error { return message }
    return "\(error)"
}

func persistChildTableLocked() throws {
    guard let path = childTableFile else { return }
    var records: [String: ChildRecord] = [:]
    for (name, child) in children {
        records[name] = ChildRecord(
            pid: Int(child.pid),
            startSec: child.birth.startSec,
            startUsec: child.birth.startUsec
        )
    }
    let tempPath = path + ".tmp.\(getpid())"
    do {
        let data = try JSONEncoder().encode(records)
        let fd = open(tempPath, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            throw OpError.bad(
                "helper child table persist failed: cannot write \(tempPath): \(String(cString: strerror(errno)))"
            )
        }
        defer { close(fd) }
        let wrote: Bool = data.withUnsafeBytes { raw in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return true }
            var offset = 0
            while offset < data.count {
                let count = write(fd, base + offset, data.count - offset)
                if count <= 0 { return false }
                offset += count
            }
            return true
        }
        guard wrote, fsync(fd) == 0 else {
            throw OpError.bad("helper child table persist failed: table was not durably written")
        }
        guard rename(tempPath, path) == 0 else {
            throw OpError.bad(
                "helper child table persist failed: cannot replace \(path): \(String(cString: strerror(errno)))"
            )
        }
    } catch {
        unlink(tempPath)
        throw error
    }
}

func persistChildTableOrThrow(_ context: String) throws {
    do {
        try persistChildTableLocked()
    } catch {
        let reason = errorText(error)
        FileHandle.standardError.write(
            Data("MeivaPermissionsHelper: \(context): \(reason)\n".utf8)
        )
        throw OpError.bad(reason)
    }
}

func persistChildTableChangeOrLog(_ context: String) {
    do {
        try persistChildTableLocked()
    } catch {
        FileHandle.standardError.write(
            Data("MeivaPermissionsHelper: \(context): \(errorText(error))\n".utf8)
        )
    }
}

func reapableDirectChildLocked(_ pid: pid_t) -> Bool {
    var status: Int32 = 0
    let result = waitpid(pid, &status, WNOHANG)
    return result == pid || (result == -1 && errno == ECHILD)
}

func liveChildLocked(_ name: String) -> Child? {
    guard let child = children[name] else { return nil }
    if childIsAlive(child) { return child }
    if !child.direct || reapableDirectChildLocked(child.pid) {
        children.removeValue(forKey: name)
        persistChildTableChangeOrLog("child removal was not persisted")
    }
    return nil
}

@discardableResult
func pruneDeadChildrenLocked() -> Bool {
    var changed = false
    for (name, child) in Array(children) {
        guard !childIsAlive(child) else { continue }
        if child.direct && !reapableDirectChildLocked(child.pid) { continue }
        children.removeValue(forKey: name)
        changed = true
    }
    if changed {
        persistChildTableChangeOrLog("dead child removal was not persisted")
    }
    return changed
}

func reapExitedChildren() {
    withChildOwnership {
        // Do not reap Foundation-owned Process children (e.g. screen capture).
        // Each owner consumes only the direct children it actually published.
        // Adopted entries are not our direct children and drop on liveness only.
        var changed = false
        for (name, child) in Array(children) {
            if !child.direct {
                if !childIsAlive(child) {
                    children.removeValue(forKey: name)
                    changed = true
                }
                continue
            }
            var status: Int32 = 0
            let result = waitpid(child.pid, &status, WNOHANG)
            if result == child.pid || (result == -1 && errno == ECHILD && !childIsAlive(child)) {
                children.removeValue(forKey: name)
                changed = true
            }
        }
        if changed {
            persistChildTableChangeOrLog("exited child removal was not persisted")
        }
    }
}

func startChildReaper() {
    let source = DispatchSource.makeSignalSource(signal: SIGCHLD)
    source.setEventHandler(handler: reapExitedChildren)
    source.resume()
    childReaper = source
}

/// Take over the children a previous helper left running, from the table beside `socketPath`, and
/// keep that table current from here on.
func adoptChildren(forSocket socketPath: String) {
    let tablePath = ChildTable.path(forSocket: socketPath)
    let loaded = ChildTable.load(tablePath)
    withChildOwnership {
        childTableFile = tablePath
        if let loaded {
            children = loaded
            persistChildTableChangeOrLog("startup adoption table write was not persisted")
        }
    }
}

func createParentDirectory(of path: String) throws {
    let directory = URL(fileURLWithPath: path).deletingLastPathComponent()
    do {
        try FileManager.default.createDirectory(
            at: directory, withIntermediateDirectories: true
        )
    } catch {
        throw OpError.bad("could not create output directory: \(directory.path)")
    }
}

/// Spawn one direct child without an intermediate process. PR-3 will verify
/// posix_spawn's launchd ResponsiblePid inheritance through tccd
/// AUTHREQ_ATTRIBUTION; if it does not inherit, a fallback will be evaluated.
func spawnProcess(_ req: [String: Any]) throws -> [String: Any] {
    guard let name = req["name"] as? String, !name.isEmpty,
          let argv = req["argv"] as? [String], !argv.isEmpty,
          (argv[0] as NSString).isAbsolutePath,
          let env = req["env"] as? [String: String],
          let cwd = req["cwd"] as? String,
          let stdoutPath = req["stdout"] as? String,
          (stdoutPath as NSString).isAbsolutePath,
          let stderrPath = req["stderr"] as? String,
          (stderrPath as NSString).isAbsolutePath
    else {
        throw OpError.bad(
            "spawn needs non-empty name, absolute argv[0]/stdout/stderr, argv, env, cwd"
        )
    }
    return try withChildOwnership {
        if let child = liveChildLocked(name) {
            try persistChildTableOrThrow("reused child \(child.pid) for \(name) is not durable")
            return [
                "pid": child.pid, "reused": true,
                "create_time": birthEpochSeconds(child.birth),
            ]
        }
        let spawnedPID = try spawnDetachedChild(
            argv: argv, environment: env, cwd: cwd,
            stdoutPath: stdoutPath, stderrPath: stderrPath
        )
        guard let birth = processBirth(spawnedPID) else {
            throw OpError.bad("cannot read start time of spawned child \(spawnedPID)")
        }
        children[name] = Child(pid: spawnedPID, birth: birth, direct: true)
        try persistChildTableOrThrow("spawned child \(spawnedPID) for \(name) is not durable")
        return ["pid": spawnedPID, "reused": false, "create_time": birthEpochSeconds(birth)]
    }
}

/// The low-level spawn of the session table:
/// one detached child (SETSID | CLOEXEC_DEFAULT, stdio redirected to
/// append-only files, cwd set) with no bookkeeping. `environment` must be the
/// child's full environment; `MEIVA_PERMISSIONS_HELPER_PID` is stamped here.
func spawnDetachedChild(
    argv: [String], environment: [String: String], cwd: String,
    stdoutPath: String, stderrPath: String
) throws -> pid_t {
    try createParentDirectory(of: stdoutPath)
    try createParentDirectory(of: stderrPath)

    var argumentPointers = argv.map { strdup($0) }
    guard argumentPointers.allSatisfy({ $0 != nil }) else {
        argumentPointers.forEach { if let pointer = $0 { free(pointer) } }
        throw OpError.bad("could not allocate argv")
    }
    argumentPointers.append(nil)
    defer { argumentPointers.forEach { if let pointer = $0 { free(pointer) } } }

    var childEnvironment = environment
    childEnvironment["MEIVA_PERMISSIONS_HELPER_PID"] = String(getpid())
    var environmentPointers = childEnvironment.map { key, value in strdup("\(key)=\(value)") }
    guard environmentPointers.allSatisfy({ $0 != nil }) else {
        environmentPointers.forEach { if let pointer = $0 { free(pointer) } }
        throw OpError.bad("could not allocate envp")
    }
    environmentPointers.append(nil)
    defer { environmentPointers.forEach { if let pointer = $0 { free(pointer) } } }

    var fileActions: posix_spawn_file_actions_t?
    var attributes: posix_spawnattr_t?
    var result = posix_spawn_file_actions_init(&fileActions)
    guard result == 0 else {
        throw OpError.bad("posix_spawn file actions init failed: \(String(cString: strerror(result)))")
    }
    defer { posix_spawn_file_actions_destroy(&fileActions) }
    result = posix_spawnattr_init(&attributes)
    guard result == 0 else {
        throw OpError.bad("posix_spawn attributes init failed: \(String(cString: strerror(result)))")
    }
    defer { posix_spawnattr_destroy(&attributes) }

    // Reset the child's signal state explicitly: children inherit the calling
    // thread's signal mask and the process's dispositions through posix_spawn,
    // and a spawn from a GCD worker thread inherits libdispatch's blocked signals including
    // SIGTERM — without this reset the child never sees SIGTERM (same fix family as
    // meiva_meta_harness/pty_sessions/session.py's SIG_DFL reset before spawning a shell).
    let spawnFlags = Int16(
        POSIX_SPAWN_SETSID | POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSIGDEF
            | POSIX_SPAWN_SETSIGMASK
    )
    var signalsToDefault = sigset_t()
    sigemptyset(&signalsToDefault)
    for signum in [SIGHUP, SIGINT, SIGTERM, SIGPIPE] {
        sigaddset(&signalsToDefault, signum)
    }
    var emptySignalMask = sigset_t()
    sigemptyset(&emptySignalMask)
    let setupResults = [
        posix_spawnattr_setflags(&attributes, spawnFlags),
        posix_spawnattr_setsigdefault(&attributes, &signalsToDefault),
        posix_spawnattr_setsigmask(&attributes, &emptySignalMask),
        posix_spawn_file_actions_addopen(
            &fileActions, STDIN_FILENO, "/dev/null", O_RDONLY, mode_t(0)
        ),
        posix_spawn_file_actions_addopen(
            &fileActions, STDOUT_FILENO, stdoutPath,
            O_WRONLY | O_CREAT | O_APPEND, mode_t(0o644)
        ),
        posix_spawn_file_actions_addopen(
            &fileActions, STDERR_FILENO, stderrPath,
            O_WRONLY | O_CREAT | O_APPEND, mode_t(0o644)
        ),
        posix_spawn_file_actions_addchdir_np(&fileActions, cwd),
    ]
    if let failure = setupResults.first(where: { $0 != 0 }) {
        throw OpError.bad("posix_spawn setup failed: \(String(cString: strerror(failure)))")
    }

    var spawnedPID: pid_t = 0
    let spawnResult = argumentPointers.withUnsafeMutableBufferPointer { argvBuffer in
        environmentPointers.withUnsafeMutableBufferPointer { envBuffer in
            posix_spawn(
                &spawnedPID, argvBuffer[0], &fileActions, &attributes,
                argvBuffer.baseAddress, envBuffer.baseAddress
            )
        }
    }
    guard spawnResult == 0 else {
        throw OpError.bad("posix_spawn failed: \(String(cString: strerror(spawnResult)))")
    }
    return spawnedPID
}

func sessionList(_ req: [String: Any]) throws -> [String: Any] {
    let prefix: String
    if let supplied = req["prefix"] {
        guard let supplied = supplied as? String else {
            throw OpError.bad("session_list prefix must be a string")
        }
        prefix = supplied
    } else {
        prefix = ""
    }
    let sessions: [[String: Any]] = withChildOwnership {
        pruneDeadChildrenLocked()
        return children
            .filter { $0.key.hasPrefix(prefix) }
            .sorted { $0.key < $1.key }
            .map { name, child in
                ["name": name, "pid": child.pid, "alive": childIsAlive(child)]
            }
    }
    return ["sessions": sessions]
}

func sessionHas(_ req: [String: Any]) throws -> [String: Any] {
    guard let name = req["name"] as? String else {
        throw OpError.bad("session_has needs string name")
    }
    let alive = withChildOwnership { liveChildLocked(name) != nil }
    return ["alive": alive]
}

func signalSession(_ req: [String: Any]) throws -> [String: Any] {
    guard let signalNumber = req["sig"] as? Int,
          let signalValue = Int32(exactly: signalNumber), signalValue > 0
    else { throw OpError.bad("signal needs positive int sig") }
    let name = req["name"] as? String
    let requestedPID = req["pid"] as? Int
    guard (name == nil) != (requestedPID == nil) else {
        throw OpError.bad("signal needs exactly one of name or pid")
    }

    if let name {
        return try withChildOwnership {
            guard let child = liveChildLocked(name) else {
                throw OpError.bad("unknown session: \(name)")
            }
            guard getsid(child.pid) == child.pid, getpgid(child.pid) == child.pid,
                  processBirth(child.pid) == child.birth else {
                throw OpError.bad("session identity or group changed: \(name)")
            }
            return ["sent": killpg(child.pid, signalValue) == 0]
        }
    }
    guard let requestedPID, requestedPID > 0, let exactPID = pid_t(exactly: requestedPID) else {
        throw OpError.bad("signal pid must be positive")
    }
    return ["sent": kill(exactPID, signalValue) == 0]
}
