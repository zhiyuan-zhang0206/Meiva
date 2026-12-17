// Appended to the production child and helper-stop source by test_helper_child_custody_contract.py.
// The test inserts barriers at existing native calls; production has no hooks.
let sessionSignalEntered = DispatchSemaphore(value: 0)
let sessionSignalRelease = DispatchSemaphore(value: 0)
let nativeReapCompleted = DispatchSemaphore(value: 0)
let shutdownEntered = DispatchSemaphore(value: 0)
let shutdownRelease = DispatchSemaphore(value: 0)
let fixtureMode = CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "custody"

func require(_ condition: @autoclosure () -> Bool, _ message: String) throws {
    if !condition() { throw OpError.bad(message) }
}

func observedWaitpid(_ pid: pid_t, _ status: UnsafeMutablePointer<Int32>?, _ flags: Int32) -> pid_t {
    let result = Darwin.waitpid(pid, status, flags)
    if result > 0 { nativeReapCompleted.signal() }
    return result
}

func pausedSessionSignal(_ pid: pid_t, _ signalValue: Int32) -> Int32 {
    sessionSignalEntered.signal()
    guard sessionSignalRelease.wait(timeout: .now() + 5) == .success else { return -1 }
    return Darwin.kill(pid, signalValue)
}

func pausedHelperStopIntent(_ runDir: String) throws {
    if fixtureMode == "custody" {
        shutdownEntered.signal()
        guard shutdownRelease.wait(timeout: .now() + 5) == .success else {
            throw OpError.bad("shutdown intent barrier timed out")
        }
    }
    try StopIntent.store(runDir)
}

func expectRefusal(_ body: () throws -> Void) throws {
    do { try body() }
    catch { return }
    throw OpError.bad("unsafe helper shutdown/admission was accepted")
}

func startReaping() -> DispatchSemaphore {
    let started = DispatchSemaphore(value: 0)
    let finished = DispatchSemaphore(value: 0)
    DispatchQueue.global().async {
        started.signal()
        reapExitedChildren()
        finished.signal()
    }
    precondition(started.wait(timeout: .now() + 5) == .success)
    return finished
}

func exitWithoutReaping(_ pid: pid_t) throws {
    try require(Darwin.kill(pid, SIGKILL) == 0, "fixture child did not exit")
    var info = siginfo_t()
    // WNOWAIT observes a real exited child while retaining its PID. A sleep
    // here would let the reaper run too early and make the regression flaky.
    try require(waitid(P_PID, id_t(pid), &info, WEXITED | WNOWAIT) == 0,
                "could not observe the fixture child's retained exit")
}

func runCustodyTests() throws {
    let directory = CommandLine.arguments[1]
    setenv("MEIVA_PERMISSIONS_HELPER_ROOT_SEED", directory + "/seed.json", 1)
    if fixtureMode == "crash-after-intent" {
        _ = try requestHelperShutdown(runDir: directory)
        _exit(73)
    }
    if fixtureMode == "restart-after-intent" {
        let retained = try helperShouldExitBeforeStart()
        try require(retained, "restart lost durable helper stop")
        print("helper stopped before native startup")
        return
    }
    let session = try spawnProcess([
        "name": "fixture-session", "argv": ["/bin/sleep", "5"], "cwd": directory,
        "env": [String: String](), "stdout": directory + "/session.out",
        "stderr": directory + "/session.err",
    ])
    guard let sessionPID = session["pid"] as? pid_t else { throw OpError.bad("session pid missing") }
    try expectRefusal { _ = try requestHelperShutdown(runDir: directory) }
    let signalled = DispatchSemaphore(value: 0)
    DispatchQueue.global().async {
        do { _ = try signalSession(["name": "fixture-session", "sig": Int(SIGTERM)]) }
        catch { FileHandle.standardError.write(Data("session signal error: \(error)\n".utf8)) }
        signalled.signal()
    }
    try require(sessionSignalEntered.wait(timeout: .now() + 5) == .success, "session signal absent")
    try exitWithoutReaping(sessionPID)
    let sessionReaped = startReaping()
    try require(nativeReapCompleted.wait(timeout: .now() + 0.2) == .timedOut,
                "native waitpid escaped named session signal ownership boundary")
    sessionSignalRelease.signal()
    try require(signalled.wait(timeout: .now() + 5) == .success, "session signal deadlocked")
    try require(sessionReaped.wait(timeout: .now() + 5) == .success, "session reap deadlocked")
    try require(nativeReapCompleted.wait(timeout: .now() + 5) == .success, "session was not reaped")
    let sessionAlive = try sessionHas(["name": "fixture-session"])["alive"] as? Bool
    try require(sessionAlive == false,
                "reaped session retained a signalable PID")

    // A direct child outside both owner tables belongs to another native owner
    // (Foundation Process in the helper). The helper reaper must leave it alone.
    let other = try spawnDetachedChild(
        argv: ["/bin/sh", "-c", "exit 37"], environment: [:], cwd: directory,
        stdoutPath: directory + "/other.out", stderrPath: directory + "/other.err"
    )
    usleep(100_000)
    reapExitedChildren()
    var status: Int32 = 0
    try require(Darwin.waitpid(other, &status, 0) == other, "helper stole another owner's child")
    try require(status == 37 << 8, "other native owner lost its exit status")
    print("named-session ownership, native exits, and foreign-child isolation passed")

    try expectRefusal { _ = try requestHelperShutdown(runDir: directory + "/foreign") }
    let shutdownAccepted = DispatchSemaphore(value: 0)
    DispatchQueue.global().async {
        if let reply = try? requestHelperShutdown(runDir: directory),
           reply["stopping"] as? Bool == true { shutdownAccepted.signal() }
    }
    try require(shutdownEntered.wait(timeout: .now() + 5) == .success, "shutdown did not enter")
    let spawnRejected = DispatchSemaphore(value: 0)
    DispatchQueue.global().async {
        do {
            _ = try spawnProcess([
                "name": "late", "argv": ["/bin/sleep", "0"], "env": [String: String](),
                "cwd": directory, "stdout": directory + "/late.out", "stderr": directory + "/late.err",
            ])
        } catch let OpError.bad(message) {
            if message == "helper retirement has closed admission" { spawnRejected.signal() }
        } catch {}
    }
    try require(spawnRejected.wait(timeout: .now() + 0.1) == .timedOut, "spawn escaped shutdown lock")
    shutdownRelease.signal()
    try require(shutdownAccepted.wait(timeout: .now() + 5) == .success, "shutdown was not acknowledged")
    try require(spawnRejected.wait(timeout: .now() + 5) == .success, "spawn admitted after shutdown")
    let retained = try helperShouldExitBeforeStart()
    try require(retained, "shutdown did not persist helper intent")
    print("helper shutdown admission passed")
}

do { try runCustodyTests() }
catch {
    FileHandle.standardError.write(Data("native child custody failed: \(error)\n".utf8))
    exit(1)
}
