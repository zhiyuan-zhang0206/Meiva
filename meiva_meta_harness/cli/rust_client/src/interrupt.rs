//! Ctrl-C while a send waits for its answer: say how to try again, then die of the signal.

use std::sync::OnceLock;

static NOTICE: OnceLock<String> = OnceLock::new();

extern "C" fn print_notice_and_die(signal: libc::c_int) {
    // Safety: a signal handler may call `write`, `signal` and `raise`; reading an initialized
    // `OnceLock` is an atomic load.
    unsafe {
        if let Some(notice) = NOTICE.get() {
            let _ = libc::write(libc::STDERR_FILENO, notice.as_ptr().cast(), notice.len());
        }
        libc::signal(signal, libc::SIG_DFL);
        libc::raise(signal);
    }
}

/// From now on Ctrl-C prints `notice`. A process started with SIGINT ignored goes on ignoring it.
pub fn print_on_ctrl_c(notice: String) {
    if NOTICE.set(notice).is_err() {
        return;
    }
    let handler: extern "C" fn(libc::c_int) = print_notice_and_die;
    // Safety: `current` is a plain C struct that `sigaction` fills, and `handler` has the signature
    // of a signal handler.
    unsafe {
        let mut current: libc::sigaction = std::mem::zeroed();
        if libc::sigaction(libc::SIGINT, std::ptr::null(), &mut current) == 0
            && current.sa_sigaction != libc::SIG_IGN
        {
            libc::signal(libc::SIGINT, handler as libc::sighandler_t);
        }
    }
}
