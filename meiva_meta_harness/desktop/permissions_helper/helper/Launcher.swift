// `--run -- <absolute executable> [args...]`: run one command as a child of this signed binary,
// forward the termination signals to it and exit with its status. It opens no socket and touches
// no desktop API.

import Darwin

// This launcher path stays single-threaded. The main thread changes the PID
// only with the forwarding signals blocked.
nonisolated(unsafe) var wrappedPID: sig_atomic_t = 0

func forwardWrappedSignal(_ sig: Int32) {
    let pid = wrappedPID
    if pid > 0 {
        let savedErrno = errno
        _ = kill(pid, sig)
        errno = savedErrno
    }
}

func runWrappedProcess(argv: UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>) -> Int32 {
    let signals = [SIGTERM, SIGINT, SIGHUP]
    var forwarded = sigset_t()
    sigemptyset(&forwarded)
    for sig in signals {
        sigaddset(&forwarded, sig)
    }
    var childMask = sigset_t()
    let maskError = pthread_sigmask(SIG_BLOCK, &forwarded, &childMask)
    guard maskError == 0 else { return launcherFailure("pthread_sigmask", maskError) }
    var action = sigaction()
    action.__sigaction_u.__sa_handler = forwardWrappedSignal
    action.sa_mask = forwarded
    for sig in signals {
        if sigaction(sig, &action, nil) != 0 { return launcherFailure("sigaction", errno) }
    }
    signal(SIGCHLD, SIG_DFL)

    for sig in signals {
        sigdelset(&childMask, sig)
    }

    var attrs: posix_spawnattr_t?
    let initError = posix_spawnattr_init(&attrs)
    guard initError == 0 else { return launcherFailure("posix_spawnattr_init", initError) }
    defer { posix_spawnattr_destroy(&attrs) }
    let flagsError = posix_spawnattr_setflags(&attrs, Int16(POSIX_SPAWN_SETSIGMASK))
    guard flagsError == 0 else { return launcherFailure("posix_spawnattr_setflags", flagsError) }
    let childMaskError = posix_spawnattr_setsigmask(&attrs, &childMask)
    guard childMaskError == 0 else {
        return launcherFailure("posix_spawnattr_setsigmask", childMaskError)
    }

    var child: pid_t = 0
    let spawnError = posix_spawn(&child, argv[0], nil, &attrs, argv, environ)
    guard spawnError == 0 else {
        _ = launcherFailure("posix_spawn", spawnError)
        return spawnError == ENOENT ? 127 : 126
    }
    wrappedPID = child
    let unblockError = pthread_sigmask(SIG_UNBLOCK, &forwarded, nil)
    guard unblockError == 0 else { return launcherFailure("pthread_sigmask", unblockError) }

    // Observe the exit before reaping so the handler can never signal a reused PID.
    var info = siginfo_t()
    while waitid(P_PID, id_t(child), &info, WEXITED | WNOWAIT) != 0 {
        if errno != EINTR { return launcherFailure("waitid", errno) }
    }
    let blockError = pthread_sigmask(SIG_BLOCK, &forwarded, nil)
    guard blockError == 0 else { return launcherFailure("pthread_sigmask", blockError) }
    wrappedPID = 0
    var status: Int32 = 0
    while waitpid(child, &status, 0) == -1 {
        if errno != EINTR { return launcherFailure("waitpid", errno) }
    }
    // Darwin's wait status macros are unavailable to Swift.
    let signal = status & 0x7f
    return signal == 0 ? (status >> 8) & 0xff : 128 + signal
}

func launcherFailure(_ operation: String, _ code: Int32) -> Int32 {
    fputs("MeivaPermissionsHelper --run: \(operation): \(String(cString: strerror(code)))\n", stderr)
    return 1
}
