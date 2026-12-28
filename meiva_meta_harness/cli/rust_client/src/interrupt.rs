//! Ctrl-C while a send waits for its answer: say how to try again, then die of the signal.

use std::ptr;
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

/// Ctrl-C prints the notice until this is dropped.
#[must_use]
pub struct NoticeOnCtrlC {
    /// What Ctrl-C did before; `None` when nothing was changed.
    before: Option<libc::sigaction>,
}

impl NoticeOnCtrlC {
    /// A process started with SIGINT ignored goes on ignoring it.
    pub fn new(notice: String) -> Self {
        if NOTICE.set(notice).is_err() {
            return Self { before: None };
        }
        let handler: extern "C" fn(libc::c_int) = print_notice_and_die;
        // Safety: both structs are plain C structs that are valid when zeroed, and `handler` has the
        // signature of a signal handler.
        unsafe {
            let mut before: libc::sigaction = std::mem::zeroed();
            if libc::sigaction(libc::SIGINT, ptr::null(), &mut before) != 0
                || before.sa_sigaction == libc::SIG_IGN
            {
                return Self { before: None };
            }
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = handler as libc::sighandler_t;
            libc::sigemptyset(&mut action.sa_mask);
            let installed = libc::sigaction(libc::SIGINT, &action, ptr::null_mut()) == 0;
            Self {
                before: installed.then_some(before),
            }
        }
    }
}

impl Drop for NoticeOnCtrlC {
    fn drop(&mut self) {
        if let Some(before) = &self.before {
            // Safety: `before` is what `sigaction` itself reported.
            unsafe {
                libc::sigaction(libc::SIGINT, before, ptr::null_mut());
            }
        }
    }
}
