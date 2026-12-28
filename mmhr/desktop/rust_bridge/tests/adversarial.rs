//! End-to-end adversarial process tests for `meiva-mcp-bridge`.

use std::ffi::OsString;
use std::io::{Read, Write};
use std::os::unix::ffi::OsStringExt;
use std::os::unix::net::UnixListener;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

fn bridge_bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_meiva-mcp-bridge"))
}

#[test]
fn huge_11_mib_garbage_stdin_line_returns_parse_error_and_stays_alive() {
    let mut child = Command::new(bridge_bin())
        .args(["--kind", "browser", "--socket", "/tmp/nonexistent-rb.sock"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let writer = thread::spawn(move || {
        let block = vec![b'A'; 64 * 1024];
        for _ in 0..(11 * 16) {
            stdin.write_all(&block).unwrap();
        }
        stdin.write_all(b"\n").unwrap();
        stdin
            .write_all(br#"{"jsonrpc":"2.0","id":9,"method":"ping"}"#)
            .unwrap();
        stdin.write_all(b"\n").unwrap();
        drop(stdin);
    });
    let output = child.wait_with_output().unwrap();
    writer.join().unwrap();
    assert_eq!(output.status.code(), Some(0));
    let text = String::from_utf8(output.stdout).unwrap();
    let lines: Vec<serde_json::Value> = text
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect();
    assert_eq!(lines.len(), 2);
    assert_eq!(lines[0]["error"]["code"], -32700);
    assert_eq!(lines[1]["id"], 9);
    assert_eq!(lines[1]["result"], serde_json::json!({}));
}

#[test]
fn non_utf8_cli_argument_exits_cleanly_without_panic() {
    let output = Command::new(bridge_bin())
        .arg(OsString::from("--kind"))
        .arg(OsString::from_vec(vec![0xff, 0xfe]))
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("UTF-8"), "stderr={stderr}");
    assert!(!stderr.contains("panicked"), "stderr={stderr}");
}

#[test]
fn stdout_epipe_exits_cleanly_without_hang_or_panic() {
    let mut child = Command::new(bridge_bin())
        .args(["--kind", "browser", "--socket", "/tmp/nonexistent-rb.sock"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    // Immediately drop stdout read end so the first reply encounters EPIPE.
    drop(child.stdout.take());
    let mut stdin = child.stdin.take().unwrap();
    for i in 0..5 {
        let _ = writeln!(stdin, r#"{{"jsonrpc":"2.0","id":{i},"method":"ping"}}"#);
    }
    drop(stdin);
    let status = child.wait().unwrap();
    assert_eq!(status.code(), Some(0));
}

#[test]
fn sigterm_unblocks_and_exits_promptly() {
    let sock_dir = std::env::temp_dir().join(format!("meiva-rb-sigterm-{}", std::process::id()));
    let _ = std::fs::create_dir_all(&sock_dir);
    let sock = sock_dir.join("d.sock");
    let _ = std::fs::remove_file(&sock);
    let _listener = UnixListener::bind(&sock).unwrap();

    let mut child = Command::new(bridge_bin())
        .args(["--kind", "browser", "--socket"])
        .arg(&sock)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    // Keep stdin open and send one ping first to ensure signal handlers are installed.
    let mut stdin = child.stdin.take().unwrap();
    let mut stdout = child.stdout.take().unwrap();
    writeln!(stdin, r#"{{"jsonrpc":"2.0","id":1,"method":"ping"}}"#).unwrap();
    stdin.flush().unwrap();
    let mut buf = [0u8; 256];
    let n = stdout.read(&mut buf).unwrap();
    assert!(n > 0);

    let start = Instant::now();
    unsafe {
        libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
    }
    let status = loop {
        if let Some(st) = child.try_wait().unwrap() {
            break st;
        }
        assert!(
            start.elapsed() < Duration::from_secs(5),
            "bridge did not exit on SIGTERM"
        );
        thread::sleep(Duration::from_millis(20));
    };
    assert_eq!(status.code(), Some(0));
    let _ = std::fs::remove_file(&sock);
    let _ = std::fs::remove_dir(&sock_dir);
}

#[test]
fn sigterm_ends_a_reply_that_nobody_reads() {
    let sock_dir = std::env::temp_dir().join(format!("meiva-rb-unread-{}", std::process::id()));
    let _ = std::fs::create_dir_all(&sock_dir);
    let sock = sock_dir.join("d.sock");
    let _ = std::fs::remove_file(&sock);
    let listener = UnixListener::bind(&sock).unwrap();
    let daemon = thread::spawn(move || {
        let (mut conn, _) = listener.accept().unwrap();
        let mut buf = [0u8; 4096];
        assert!(conn.read(&mut buf).unwrap() > 0);
        // Like a screenshot, far more than a pipe holds.
        let data = "A".repeat(1024 * 1024);
        writeln!(conn, r#"{{"id":1,"ok":true,"result":{{"data":"{data}"}}}}"#).unwrap();
    });

    let mut child = Command::new(bridge_bin())
        .args(["--kind", "browser", "--socket"])
        .arg(&sock)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let mut stdout = child.stdout.take().unwrap();
    writeln!(
        stdin,
        r#"{{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{{"name":"shot"}}}}"#
    )
    .unwrap();
    daemon.join().unwrap();
    // The first byte says that the reply is being written.
    stdout.read_exact(&mut [0u8; 1]).unwrap();
    thread::sleep(Duration::from_millis(200));

    unsafe {
        libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
    }
    let start = Instant::now();
    let status = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break Some(status);
        }
        if start.elapsed() > Duration::from_secs(5) {
            let _ = child.kill();
            let _ = child.wait();
            break None;
        }
        thread::sleep(Duration::from_millis(20));
    };
    let _ = std::fs::remove_dir_all(&sock_dir);
    let status = status.expect("bridge did not exit on SIGTERM");
    assert_eq!(status.code(), Some(0));
}
