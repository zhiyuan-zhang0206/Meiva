//! The compiled `meiva` against a Host and a `meiva-root` that misbehave, on throwaway homes and ports.

use std::ffi::OsString;
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, TcpStream};
use std::os::fd::OwnedFd;
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, Receiver};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::thread::JoinHandle;

use serde_json::{json, Value};

const AGENT: &str = "0198c1a0-0000-7000-8000-000000000001";
/// 36 characters with every dash where a UUID has one, and one more at the end.
const EXTRA_DASH: &str = "0198c1a0-0000-7000-8000-00000000000-";
/// Two CJK characters and an emoji.
const LABEL: &str = "\u{5ba1}\u{8ba1} \u{1f980}";
const LOOPBACK: IpAddr = IpAddr::V4(Ipv4Addr::LOCALHOST);

struct Request {
    line: String,
    body: Vec<u8>,
}

/// An HTTP server on its own port. Each request is reported on `requests` before it is answered.
struct Server {
    addr: SocketAddr,
    requests: Receiver<Request>,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl Server {
    fn start(ip: IpAddr, answer: impl Fn(&str) -> Vec<u8> + Send + 'static) -> Self {
        let listener = TcpListener::bind((ip, 0)).unwrap();
        let addr = listener.local_addr().unwrap();
        let stop = Arc::new(AtomicBool::new(false));
        let stopped = stop.clone();
        let (seen, requests) = channel();
        let thread = std::thread::spawn(move || {
            for stream in listener.incoming() {
                if stopped.load(Ordering::SeqCst) {
                    return;
                }
                let mut stream = stream.unwrap();
                let request = read_request(&stream);
                let line = request.line.clone();
                let _ = seen.send(request);
                let _ = stream.write_all(&answer(&line));
            }
        });
        Self {
            addr,
            requests,
            stop,
            thread: Some(thread),
        }
    }

    fn port(&self) -> u16 {
        self.addr.port()
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        let _ = TcpStream::connect(self.addr);
        let _ = self.thread.take().unwrap().join();
    }
}

fn read_request(stream: &TcpStream) -> Request {
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    reader.read_line(&mut line).unwrap();
    let mut length = 0;
    loop {
        let mut header = String::new();
        reader.read_line(&mut header).unwrap();
        if header.trim().is_empty() {
            break;
        }
        if let Some(value) = header.strip_prefix("Content-Length: ") {
            length = value.trim().parse().unwrap();
        }
    }
    let mut body = vec![0; length];
    reader.read_exact(&mut body).unwrap();
    Request { line, body }
}

fn reply(status: u16, body: &str) -> Vec<u8> {
    format!(
        "HTTP/1.1 {status} X\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    )
    .into_bytes()
}

fn row(extra: Value) -> Value {
    let mut row = json!({
        "agent": AGENT, "harness": "meiva", "node": "demo", "display_to_user": true,
        "alias": 7, "label": LABEL, "last_active_at": "2026-12-25T08:00:00Z",
    });
    for (key, value) in extra.as_object().unwrap() {
        row[key] = value.clone();
    }
    row
}

fn roster(rows: Vec<Value>, unavailable: &[&str]) -> Vec<u8> {
    let body = json!({ "agents": rows, "unavailable_hosts": unavailable });
    reply(200, &body.to_string())
}

/// A port of this machine that nobody listens on.
fn closed_port() -> u16 {
    let listener = TcpListener::bind((LOOPBACK, 0)).unwrap();
    listener.local_addr().unwrap().port()
}

/// `<dir>/host` is a Host home; `<dir>` is the user's home.
struct Home {
    dir: PathBuf,
}

impl Home {
    fn new(name: &str, host_json: Value) -> Self {
        let dir = std::env::temp_dir().join(format!("meiva-cli-rel-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        write_host_home(&dir.join("host"), &host_json);
        Self { dir }
    }

    fn with_ports(name: &str, browser_port: u16, root_port: u16) -> Self {
        let deploy = json!({ "browser_port": browser_port, "root_port": root_port });
        Self::new(name, json!({ "node": "demo", "deploy": deploy }))
    }

    fn meiva(&self, args: &[&str]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_meiva"));
        command
            .args(args)
            .env("HOME", &self.dir)
            .env("MEIVA_NODE_HOME", self.dir.join("host"))
            .env_remove("MEIVA_PYTHON_CLI")
            .stdin(Stdio::null())
            .stdout(Stdio::piped());
        command
    }
}

impl Drop for Home {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

fn write_host_home(home: &Path, host_json: &Value) {
    fs::create_dir_all(home).unwrap();
    fs::write(home.join("host.json"), host_json.to_string()).unwrap();
    let token = home.join("meiva.token");
    fs::write(&token, "t".repeat(40)).unwrap();
    fs::set_permissions(&token, fs::Permissions::from_mode(0o600)).unwrap();
}

/// Held while a child starts and while an executable is written. A child that starts meanwhile would
/// inherit what is open: on macOS another child's pipe, which cannot be close-on-exec from the start,
/// and on Linux the executable, which then cannot run ("Text file busy").
static STARTING: Mutex<()> = Mutex::new(());

fn starting() -> MutexGuard<'static, ()> {
    STARTING.lock().unwrap_or_else(PoisonError::into_inner)
}

trait Run {
    fn start(&mut self) -> Child;
    fn run(&mut self) -> Output;
}

impl Run for Command {
    fn start(&mut self) -> Child {
        let _one = starting();
        self.spawn().unwrap()
    }

    fn run(&mut self) -> Output {
        self.stderr(Stdio::piped());
        self.start().wait_with_output().unwrap()
    }
}

fn stdout(output: &Output) -> String {
    String::from_utf8(output.stdout.clone()).unwrap()
}

fn stderr(output: &Output) -> String {
    String::from_utf8_lossy(&output.stderr).into_owned()
}

fn json_out(output: &Output) -> Value {
    serde_json::from_slice(&output.stdout).unwrap_or_else(|e| panic!("{e}: {}", stderr(output)))
}

// ---- output ----

#[test]
fn a_reader_that_leaves_early_ends_the_command_like_any_unix_tool() {
    let (go, wait) = channel::<()>();
    let host = Server::start(LOOPBACK, move |_| {
        let _ = wait.recv();
        roster(vec![row(json!({}))], &[])
    });
    let home = Home::with_ports("epipe", host.port(), closed_port());
    let mut child = home.meiva(&["agents", "ls"]).stderr(Stdio::piped()).start();
    drop(child.stdout.take());
    go.send(()).unwrap();
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.signal(), Some(libc::SIGPIPE), "{output:?}");
    assert_eq!(stderr(&output), "");
}

#[test]
fn output_that_cannot_be_written_is_an_error_not_a_panic() {
    let page = json!({ "head_seq": "1", "items": ["x".repeat(4 << 20)], "run_status": "idle" });
    let host = Server::start(LOOPBACK, move |_| reply(200, &page.to_string()));
    let home = Home::with_ports("eagain", host.port(), closed_port());
    // Nobody reads the other end, and a full non-blocking pipe refuses the write.
    let (theirs, _unread) = UnixStream::pair().unwrap();
    theirs.set_nonblocking(true).unwrap();
    let output = home
        .meiva(&["agents", "timeline", "7"])
        .stdout(Stdio::from(OwnedFd::from(theirs)))
        .run();
    assert_eq!(output.status.code(), Some(1), "{}", stderr(&output));
    assert!(stderr(&output).contains("cannot write to stdout"));
}

// ---- malformed values ----

#[test]
fn a_target_with_an_extra_dash_is_a_usage_error() {
    let home = Home::with_ports("dash", closed_port(), closed_port());
    let output = home.meiva(&["agents", "status", EXTRA_DASH]).run();
    assert_eq!(output.status.code(), Some(2), "{}", stderr(&output));
    assert!(stderr(&output).contains("expected an integer agent ID or UUIDv7"));
}

#[test]
fn malformed_roster_rows_are_skipped_and_the_others_are_shown() {
    let host = Server::start(LOOPBACK, |_| {
        roster(
            vec![
                row(json!({ "agent": EXTRA_DASH })),
                row(json!({ "last_active_at": "2026-12-25T08:00:0\u{e9}+00:00" })),
                row(json!({ "last_active_at": "2026-12-25T08:00:00+0\u{e9}0" })),
                row(json!({})),
            ],
            &[],
        )
    });
    let home = Home::with_ports("rows", host.port(), closed_port());
    let output = home.meiva(&["agents", "ls"]).run();
    assert_eq!(output.status.code(), Some(0), "{}", stderr(&output));
    let expected = format!("7\t{AGENT}\tdemo\tmeiva\tyes\t{LABEL}\t2026-12-25T08:00:00+00:00\t-");
    assert_eq!(
        stdout(&output).lines().skip(1).collect::<Vec<_>>(),
        [expected]
    );
    let skipped = stderr(&output);
    for number in 1..=3 {
        assert!(skipped.contains(&format!("skipped roster row {number}: ")));
    }
}

// ---- where the Host and meiva-root are ----

#[test]
fn meiva_root_is_asked_where_host_json_binds_it() {
    let root = Server::start(IpAddr::V6(Ipv6Addr::LOCALHOST), |_| {
        reply(
            200,
            r#"{"current_release":"rel-1","host_healthy":true,"web_healthy":true}"#,
        )
    });
    let host = Server::start(LOOPBACK, |line| {
        if line.contains("/healthz") {
            reply(200, r#"{"ok":true,"sha":"abc"}"#)
        } else {
            roster(vec![row(json!({}))], &[])
        }
    });
    let home = Home::new(
        "bind",
        json!({
            "node": "demo",
            "deploy": { "browser_port": host.port(), "root_port": root.port() },
            "peer": { "host": "::1", "port": 1, "endpoints": {} },
        }),
    );
    let output = home.meiva(&["status"]).run();
    assert_eq!(
        stdout(&output),
        "node=demo host_healthy=true sha=abc root_reachable=true\n  \
         current=rel-1 previous=- web_healthy=true bridges=0\n"
    );
    let machines = json_out(&home.meiva(&["machines", "--json"]).run());
    let local = &machines["machines"][0];
    assert_eq!(
        local["endpoint"],
        format!("http://[::1]:{}", root.port()).as_str()
    );
    assert_eq!(local["host_healthy"], true);
}

#[test]
fn the_token_is_not_sent_to_an_address_of_another_machine() {
    let host = Server::start(LOOPBACK, |_| reply(200, r#"{"ok":true}"#));
    let home = Home::new(
        "foreign",
        json!({
            "node": "demo",
            "deploy": { "browser_port": host.port(), "root_port": closed_port() },
            "peer": { "host": "192.0.2.1", "port": 1, "endpoints": {} },
        }),
    );
    let output = home.meiva(&["status"]).run();
    assert_eq!(output.status.code(), Some(0));
    assert!(stderr(&output).contains("192.0.2.1 is not an address of this machine"));
}

#[test]
fn a_home_that_is_not_utf8_never_falls_back_to_the_default_host() {
    let host = Server::start(LOOPBACK, |_| roster(vec![], &[]));
    let home = Home::with_ports("raw-home", closed_port(), closed_port());
    let deploy = json!({ "browser_port": host.port() });
    write_host_home(&home.dir.join(".meiva/host"), &json!({ "deploy": deploy }));
    let output = home
        .meiva(&["agents", "ls"])
        .env(
            "MEIVA_NODE_HOME",
            OsString::from_vec(b"/missing/\xff".to_vec()),
        )
        .run();
    assert_eq!(output.status.code(), Some(1));
    assert!(host.requests.try_recv().is_err(), "asked the default Host");
}

#[test]
fn home_is_not_needed_for_an_absolute_host_home_and_a_doubled_slash_stays_below_it() {
    let host = Server::start(LOOPBACK, |_| roster(vec![], &[]));
    let home = Home::with_ports("home", host.port(), closed_port());
    let no_home = home.meiva(&["agents", "ls"]).env_remove("HOME").run();
    assert_eq!(no_home.status.code(), Some(0), "{}", stderr(&no_home));
    let empty_home = home.meiva(&["agents", "ls"]).env("HOME", "").run();
    assert_eq!(empty_home.status.code(), Some(0), "{}", stderr(&empty_home));
    let doubled = home
        .meiva(&["agents", "ls"])
        .env("MEIVA_NODE_HOME", "~//host")
        .run();
    assert_eq!(doubled.status.code(), Some(0), "{}", stderr(&doubled));
}

#[test]
fn an_unreadable_host_json_is_not_reported_as_missing() {
    let home = Home::with_ports("loop", closed_port(), closed_port());
    let config = home.dir.join("host/host.json");
    fs::remove_file(&config).unwrap();
    std::os::unix::fs::symlink(&config, &config).unwrap();
    let output = home.meiva(&["agents", "ls"]).run();
    assert_eq!(output.status.code(), Some(1));
    assert!(
        stderr(&output).contains("failed to read"),
        "{}",
        stderr(&output)
    );
}

#[test]
fn a_malformed_token_is_refused_without_repeating_it() {
    let home = Home::with_ports("token", closed_port(), closed_port());
    let token = home.dir.join("host/meiva.token");
    for secret in [
        format!("{}\r\nX-Injected: 1", "s".repeat(40)).into_bytes(),
        "s".repeat(31).into_bytes(),
        "s".repeat(2000).into_bytes(),
        [b"s".repeat(40), vec![0xff]].concat(),
    ] {
        fs::write(&token, secret).unwrap();
        let output = home.meiva(&["agents", "ls"]).run();
        assert_eq!(output.status.code(), Some(1));
        assert!(stderr(&output).contains("meiva.token"));
        assert!(!stderr(&output).contains("ssss"), "{}", stderr(&output));
    }
}

// ---- answers that are missing or wrong ----

#[test]
fn machines_does_not_invent_what_the_host_did_not_say() {
    let home = Home::new(
        "machines",
        json!({
            "node": "demo",
            "deploy": { "browser_port": closed_port(), "root_port": closed_port() },
            "peer": { "port": 1, "endpoints": { "other": "http://192.0.2.1:1" } },
        }),
    );
    let table = home.meiva(&["machines"]).run();
    assert_eq!(table.status.code(), Some(1));
    assert!(stderr(&table).contains("meiva machines: host is unreachable"));
    assert!(stdout(&table).contains("other\tpeer\t-\t-\thttp://192.0.2.1:1"));

    let output = home.meiva(&["machines", "--json"]).run();
    let answer = json_out(&output);
    assert_eq!(answer["unavailable_hosts"], Value::Null);
    for machine in answer["machines"].as_array().unwrap() {
        assert_eq!(machine["reachable"], Value::Null);
        assert_eq!(machine["agents"], Value::Null);
    }
}

#[test]
fn a_stranger_on_the_host_port_is_not_a_healthy_host() {
    let stranger = Server::start(LOOPBACK, |_| reply(200, "<html>It works!</html>"));
    let home = Home::with_ports("stranger", stranger.port(), closed_port());
    let output = home.meiva(&["status", "--json"]).run();
    assert_eq!(output.status.code(), Some(1));
    assert_eq!(json_out(&output)["host_health"]["ok"], false);
}

#[test]
fn status_says_why_meiva_root_gave_no_answer() {
    let host = Server::start(LOOPBACK, |_| reply(200, r#"{"ok":true}"#));
    let root = Server::start(LOOPBACK, |_| reply(401, r#"{"error":"unauthorized"}"#));
    let home = Home::with_ports("root-401", host.port(), root.port());
    let output = home.meiva(&["status"]).run();
    assert_eq!(output.status.code(), Some(0));
    assert!(stderr(&output).contains("host returned HTTP 401: unauthorized"));
}

#[test]
fn agent_status_says_when_the_run_status_is_missing() {
    let host = Server::start(LOOPBACK, |line| {
        if line.contains("/timeline") {
            reply(503, r#"{"error":"the peer did not answer"}"#)
        } else {
            roster(vec![row(json!({}))], &["other"])
        }
    });
    let home = Home::with_ports("run-status", host.port(), closed_port());
    let known = home.meiva(&["agents", "status", "7"]).run();
    assert_eq!(known.status.code(), Some(1));
    assert!(stdout(&known).contains("run_status: -\n"));
    assert!(stderr(&known).contains("host returned HTTP 503: the peer did not answer"));

    let unknown = home.meiva(&["agents", "status", "8"]).run();
    assert_eq!(unknown.status.code(), Some(1));
    assert!(stderr(&unknown).contains("incomplete: other"));
}

// ---- a send that does not finish ----

fn operation_key(request: &Request) -> String {
    let body: Value = serde_json::from_slice(&request.body).unwrap();
    body["operation_key"].as_str().unwrap().to_owned()
}

/// A child with `SIGINT` as `disposition`, whatever this test process inherited.
fn send_with_sigint(home: &Home, disposition: libc::sighandler_t) -> Command {
    let mut command = home.meiva(&["agents", "send", "7", "hi", "--new-operation"]);
    command.stderr(Stdio::piped());
    // Safety: `signal` is async-signal-safe.
    unsafe {
        command.pre_exec(move || {
            libc::signal(libc::SIGINT, disposition);
            Ok(())
        });
    }
    command
}

fn interrupt(pid: u32) {
    // Safety: the child is ours and has not been waited for.
    assert_eq!(unsafe { libc::kill(pid as i32, libc::SIGINT) }, 0);
}

#[test]
fn ctrl_c_during_a_send_names_the_key_to_try_again() {
    let (hold, wait) = channel::<()>();
    let host = Server::start(LOOPBACK, move |_| {
        let _ = wait.recv();
        Vec::new()
    });
    let home = Home::with_ports("ctrl-c", host.port(), closed_port());
    let child = send_with_sigint(&home, libc::SIG_DFL).start();
    let key = operation_key(&host.requests.recv().unwrap());
    interrupt(child.id());
    let output = child.wait_with_output().unwrap();
    drop(hold);
    assert_eq!(output.status.signal(), Some(libc::SIGINT));
    assert!(
        stderr(&output).contains(&format!("--client-message-id {key}\n")),
        "{}",
        stderr(&output)
    );
}

#[test]
fn ctrl_c_after_the_receipt_does_not_call_the_message_uncertain() {
    let (go, wait) = channel::<String>();
    let host = Server::start(LOOPBACK, move |_| reply(200, &wait.recv().unwrap()));
    let home = Home::with_ports("ctrl-c-late", host.port(), closed_port());
    let mut child = send_with_sigint(&home, libc::SIG_DFL).start();
    let key = operation_key(&host.requests.recv().unwrap());
    // More than a pipe holds: after its first byte the command is still printing the receipt.
    let receipt = json!({ "operation_key": key, "padding": "x".repeat(1 << 20) });
    go.send(receipt.to_string()).unwrap();
    let mut printed = child.stdout.take().unwrap();
    printed.read_exact(&mut [0]).unwrap();
    interrupt(child.id());
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.signal(), Some(libc::SIGINT));
    assert_eq!(stderr(&output), "");
}

#[test]
fn a_send_in_the_background_goes_on_after_ctrl_c() {
    let (go, wait) = channel::<String>();
    let host = Server::start(LOOPBACK, move |_| reply(200, &wait.recv().unwrap()));
    let home = Home::with_ports("sigint-ignored", host.port(), closed_port());
    let child = send_with_sigint(&home, libc::SIG_IGN).start();
    let key = operation_key(&host.requests.recv().unwrap());
    interrupt(child.id());
    go.send(json!({ "operation_key": key }).to_string())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.code(), Some(0), "{}", stderr(&output));
}

#[test]
fn only_a_refusal_or_a_receipt_settles_a_send() {
    for (answer, reason, settled) in [
        (reply(302, ""), "host returned HTTP 302", false),
        (reply(500, ""), "host returned HTTP 500", false),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{}".to_vec(),
            "invalid host HTTP response",
            false,
        ),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n9\r\n{}".to_vec(),
            "invalid host HTTP response",
            false,
        ),
        (
            reply(200, r#"{"operation_key":"#),
            "invalid host response",
            false,
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\n\xff".to_vec(),
            "invalid UTF-8 response",
            false,
        ),
        (reply(200, "{}"), "a receipt for another operation", false),
        (
            reply(200, r#"{"operation_key":"other"}"#),
            "a receipt for another operation",
            false,
        ),
        (reply(422, r#"{"error":"no"}"#), "HTTP 422: no", true),
    ] {
        let host = Server::start(LOOPBACK, move |_| answer.clone());
        let home = Home::with_ports("settled", host.port(), closed_port());
        let output = home
            .meiva(&["agents", "send", "7", "hi", "--new-operation"])
            .run();
        assert_eq!(output.status.code(), Some(1));
        let said = stderr(&output);
        assert!(said.contains(reason), "{said}");
        assert_eq!(!said.contains("--client-message-id"), settled, "{said}");
    }
}

// ---- what the native path leaves to Python ----

/// A stand-in for the Python CLI: prints its arguments and exits with argparse's status.
fn argparse(path: &Path) {
    let _one = starting();
    fs::write(path, "#!/bin/sh\nprintf '%s\\n' \"$@\"\nexit 2\n").unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

#[test]
fn argparse_judges_every_value_the_native_parser_does_not_take() {
    let home = Home::with_ports("argparse", closed_port(), closed_port());
    let python = home.dir.join("python-cli");
    argparse(&python);
    let braced = format!("{{{AGENT}}}");
    let long_key = "k".repeat(129);
    for args in [
        &["agents", "ls", "--limit", "abc"][..],
        &["agents", "ls", "--limit", "-1"],
        &["agents", "ls", "--limit"],
        &["agents", "ls", "--query", "--json"],
        &["agents", "timeline", "not-an-id"],
        &["agents", "timeline", EXTRA_DASH],
        &["agents", "timeline", &braced],
        &["agents", "timeline", "7", "--after", "--limit"],
        &[
            "agents",
            "send",
            "7",
            "hi",
            "--client-message-id",
            "--new-operation",
        ],
        &[
            "agents",
            "send",
            "7",
            "hi",
            "--client-message-id",
            "k",
            "--new-operation",
        ],
        &[
            "agents",
            "send",
            "7",
            "hi",
            "--client-message-id",
            &long_key,
        ],
        &[
            "agents",
            "send",
            "7",
            "hi",
            "--source",
            "agent",
            "--new-operation",
        ],
    ] {
        let output = home.meiva(args).env("MEIVA_PYTHON_CLI", &python).run();
        assert_eq!(
            output.status.code(),
            Some(2),
            "{args:?} {}",
            stderr(&output)
        );
        assert_eq!(stdout(&output).lines().collect::<Vec<_>>(), args);
    }
}

#[test]
fn the_python_cli_override_is_the_file_it_names() {
    let home = Home::with_ports("override", closed_port(), closed_port());
    argparse(&home.dir.join("python-cli"));
    let relative = home
        .meiva(&["--help"])
        .env("MEIVA_PYTHON_CLI", "python-cli")
        .current_dir(&home.dir)
        .run();
    assert_eq!(relative.status.code(), Some(2), "{}", stderr(&relative));

    let raw = home
        .meiva(&["--help"])
        .env(
            "MEIVA_PYTHON_CLI",
            OsString::from_vec(b"/missing/\xff".to_vec()),
        )
        .run();
    assert!(
        stderr(&raw).contains("MEIVA_PYTHON_CLI does not exist"),
        "{}",
        stderr(&raw)
    );
}

#[test]
fn a_path_entry_that_is_not_utf8_does_not_hide_the_release() {
    let home = Home::with_ports("raw-path", closed_port(), closed_port());
    let pool = home.dir.join("pool/bin");
    let release = home.dir.join("release");
    fs::create_dir_all(&pool).unwrap();
    fs::create_dir_all(release.join("bin")).unwrap();
    fs::create_dir_all(release.join(".venv/bin")).unwrap();
    {
        let _one = starting();
        fs::copy(env!("CARGO_BIN_EXE_meiva"), pool.join("meiva")).unwrap();
    }
    std::os::unix::fs::symlink(pool.join("meiva"), release.join("bin/meiva")).unwrap();
    argparse(&release.join(".venv/bin/python"));

    let mut path = b"/missing/\xff:".to_vec();
    path.extend(release.join("bin").into_os_string().into_vec());
    path.extend(b":/usr/bin:/bin");
    let output = Command::new("meiva")
        .arg("--help")
        .env("PATH", OsString::from_vec(path))
        .env_remove("MEIVA_PYTHON_CLI")
        .stdout(Stdio::piped())
        .run();
    assert_eq!(output.status.code(), Some(2), "{}", stderr(&output));
}
