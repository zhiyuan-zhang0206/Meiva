//! The one way this crate runs a child process: bounded in time and in memory.
//!
//! An operation holds the single-flight guard while its child runs, so a child that hangs, or that
//! leaves a descendant holding its output pipes, must never hold the operation with it.

use std::collections::VecDeque;
use std::fmt;
use std::io::{ErrorKind, Read};
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread;
use std::time::{Duration, Instant};

pub(crate) const MAX_OUTPUT_BYTES: usize = 64 * 1024;
const MAX_ERROR_TAIL_BYTES: usize = 4 * 1024;
const MAX_POLL: Duration = Duration::from_millis(25);
/// How long output may keep coming once the child itself is gone.
const DRAIN_GRACE: Duration = Duration::from_secs(1);

/// How a child process ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Ended {
    Exited(i32),
    Signaled(i32),
    TimedOut(Duration),
}

impl fmt::Display for Ended {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Exited(code) => write!(f, "failed with exit code {code}"),
            Self::Signaled(signal) => write!(f, "was killed by signal {signal}"),
            Self::TimedOut(limit) => write!(f, "timed out after {:.1}s", limit.as_secs_f64()),
        }
    }
}

/// A finished child and the last `max_output` bytes of each of its streams.
#[derive(Debug)]
pub(crate) struct Finished {
    pub ended: Ended,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

/// The tail of one output pipe, readable at any time; `done` disconnects at the end of the pipe.
struct Capture {
    tail: Arc<Mutex<VecDeque<u8>>>,
    done: Receiver<()>,
}

impl Capture {
    fn of(pipe: Option<impl Read + Send + 'static>, max_output: usize) -> Self {
        let tail = Arc::new(Mutex::new(VecDeque::new()));
        let (sender, done) = mpsc::channel::<()>();
        if let Some(mut pipe) = pipe {
            let shared = Arc::clone(&tail);
            let _ = thread::spawn(move || {
                let _sender = sender;
                let mut buf = [0u8; 4096];
                loop {
                    match pipe.read(&mut buf) {
                        Ok(0) => break,
                        Ok(n) => {
                            let mut out = shared.lock().unwrap_or_else(PoisonError::into_inner);
                            out.extend(&buf[..n]);
                            let overflow = out.len().saturating_sub(max_output);
                            let _ = out.drain(..overflow);
                        }
                        Err(err) if err.kind() == ErrorKind::Interrupted => {}
                        Err(_) => break,
                    }
                }
            });
        }
        Self { tail, done }
    }

    fn ends_by(&self, deadline: Instant) -> bool {
        let left = deadline.saturating_duration_since(Instant::now());
        !matches!(self.done.recv_timeout(left), Err(RecvTimeoutError::Timeout))
    }

    fn bytes(&self) -> Vec<u8> {
        let tail = self.tail.lock().unwrap_or_else(PoisonError::into_inner);
        tail.iter().copied().collect()
    }
}

fn kill_process_group(leader: u32) {
    if let Ok(pgid) = libc::pid_t::try_from(leader) {
        if pgid > 1 {
            // Spawned with `process_group(0)`, so `-pgid` is the child and its descendants only.
            let _ = unsafe { libc::kill(-pgid, libc::SIGKILL) };
        }
    }
}

fn wait_with_timeout(child: &mut Child, timeout: Duration) -> Result<Ended, String> {
    // A limit past the end of the clock is no limit.
    let deadline = Instant::now().checked_add(timeout);
    let mut poll = Duration::from_millis(1);
    loop {
        let status = child.try_wait().map_err(|err| {
            kill_process_group(child.id());
            format!("failed waiting on a subprocess: {err}")
        })?;
        if let Some(status) = status {
            return Ok(match (status.code(), status.signal()) {
                (Some(code), _) => Ended::Exited(code),
                (None, signal) => Ended::Signaled(signal.unwrap_or(0)),
            });
        }
        let left = deadline.map(|at| at.saturating_duration_since(Instant::now()));
        if left.is_some_and(|left| left.is_zero()) {
            kill_process_group(child.id());
            let _ = child.wait();
            return Ok(Ended::TimedOut(timeout));
        }
        thread::sleep(left.map_or(poll, |left| left.min(poll)));
        poll = (poll * 2).min(MAX_POLL);
    }
}

fn spawn_with_etxtbsy_retry(cmd: &mut Command, program: &Path) -> Result<Child, String> {
    // On Linux, concurrent fork+exec from sibling threads can briefly retain an O_CLOEXEC
    // writable fd to a newly written script and return ETXTBSY before the sibling exec closes it.
    let mut attempt = 0;
    loop {
        match cmd.spawn() {
            Ok(child) => return Ok(child),
            Err(err) if err.raw_os_error() == Some(libc::ETXTBSY) && attempt < 4 => {
                attempt += 1;
                thread::sleep(Duration::from_millis(10));
            }
            Err(err) => return Err(format!("failed spawning {}: {err}", program.display())),
        }
    }
}

/// Run `cmd` in a process group of its own and return once it has ended, or `timeout` is over.
///
/// Whatever still holds the output pipes shortly after the child ended is killed with the group;
/// what even escapes that is left behind rather than waited for.
pub(crate) fn run_bounded(
    cmd: &mut Command,
    timeout: Duration,
    max_output: usize,
) -> Result<Finished, String> {
    let _ = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0);
    let program = cmd.get_program().to_owned();
    let mut child = spawn_with_etxtbsy_retry(cmd, Path::new(&program))?;
    let stdout = Capture::of(child.stdout.take(), max_output);
    let stderr = Capture::of(child.stderr.take(), max_output);
    let ended = wait_with_timeout(&mut child, timeout)?;
    let drained = |deadline| stdout.ends_by(deadline) && stderr.ends_by(deadline);
    if !drained(Instant::now() + DRAIN_GRACE) {
        kill_process_group(child.id());
        let _ = drained(Instant::now() + DRAIN_GRACE);
    }
    Ok(Finished {
        ended,
        stdout: stdout.bytes(),
        stderr: stderr.bytes(),
    })
}

fn format_tail(label: &str, bytes: &[u8]) -> String {
    let text = String::from_utf8_lossy(bytes);
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    if trimmed.len() <= MAX_ERROR_TAIL_BYTES {
        format!("{label}: {trimmed}")
    } else {
        let mut start = trimmed.len() - MAX_ERROR_TAIL_BYTES;
        while !trimmed.is_char_boundary(start) {
            start += 1;
        }
        format!("{label}: ...{}", &trimmed[start..])
    }
}

pub(crate) fn format_failure_detail(stdout: &[u8], stderr: &[u8]) -> String {
    let parts: Vec<String> = [format_tail("stderr", stderr), format_tail("stdout", stdout)]
        .into_iter()
        .filter(|s| !s.is_empty())
        .collect();
    if parts.is_empty() {
        "no output".to_owned()
    } else {
        parts.join("; ")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sh(script: &str, timeout: Duration, max_output: usize) -> Finished {
        run_bounded(
            Command::new("/bin/sh").args(["-c", script]),
            timeout,
            max_output,
        )
        .expect("sh runs")
    }

    #[test]
    fn keeps_only_the_tail_of_the_output() {
        let out = sh(
            "printf 'abcdefgh'; printf 'err' >&2",
            Duration::from_secs(5),
            4,
        );
        assert_eq!(out.ended, Ended::Exited(0));
        assert_eq!(out.stdout, b"efgh");
        assert_eq!(out.stderr, b"err");
    }

    #[test]
    fn a_signal_is_not_a_timeout() {
        let out = sh("echo last words; kill -9 $$", Duration::from_secs(5), 64);
        assert_eq!(out.ended, Ended::Signaled(libc::SIGKILL));
        assert_eq!(out.stdout, b"last words\n");
    }

    #[test]
    fn a_timeout_kills_the_descendants_too() {
        let started = Instant::now();
        let limit = Duration::from_millis(200);
        let out = sh("echo $$; sleep 30 & sleep 30", limit, 64);
        assert_eq!(out.ended, Ended::TimedOut(limit));
        assert!(started.elapsed() < Duration::from_secs(10));
        let pgid: libc::pid_t = String::from_utf8_lossy(&out.stdout)
            .trim()
            .parse()
            .expect("pgid");
        // Killed members stay visible until init reaps them.
        let gone = (0..200).any(|_| {
            thread::sleep(Duration::from_millis(10));
            unsafe { libc::kill(-pgid, 0) != 0 }
        });
        assert!(gone, "process group {pgid} is still there");
    }

    #[test]
    fn a_descendant_that_keeps_the_pipes_does_not_hold_the_caller() {
        let started = Instant::now();
        let out = sh("sleep 30 & echo answer", Duration::from_secs(60), 64);
        assert_eq!(out.ended, Ended::Exited(0));
        assert_eq!(out.stdout, b"answer\n");
        assert!(started.elapsed() < Duration::from_secs(10));
    }

    #[test]
    fn a_limit_past_the_end_of_the_clock_is_no_limit() {
        assert_eq!(sh("exit 3", Duration::MAX, 64).ended, Ended::Exited(3));
    }
}
