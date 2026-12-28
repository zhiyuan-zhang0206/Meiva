//! `meiva-mcp-bridge`: lightweight static stdio MCP JSON-RPC bridge forwarding to the
//! per-machine browser or computer Unix-socket daemon.

mod paths;
mod protocol;
mod socket_link;

use crate::paths::{parse_agent_uuid, resolve_socket_path, BridgeKind, AGENT_ID_ENV};
use crate::protocol::{handle_jsonrpc_line, DaemonCaller, JSONRPC_PARSE_ERROR};
use crate::socket_link::{ReconnectingLink, CONNECT_TIMEOUT, LINE_LIMIT};
use serde_json::json;
use std::collections::BTreeMap;
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, BufRead, BufReader, Write};
use std::os::fd::AsFd;
use std::sync::atomic::{AtomicBool, Ordering};

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_termination_signal(_sig: libc::c_int) {
    STOP.store(true, Ordering::Release);
}

fn install_signal_handlers() {
    unsafe {
        // Ignore SIGPIPE so closed stdout / daemon sockets return EPIPE cleanly.
        libc::signal(libc::SIGPIPE, libc::SIG_IGN);
        let mut action: libc::sigaction = std::mem::zeroed();
        action.sa_sigaction = handle_termination_signal as *const () as usize;
        libc::sigemptyset(&mut action.sa_mask);
        // Intentionally omit SA_RESTART so blocking stdin reads unblock on SIGTERM/SIGINT.
        action.sa_flags = 0;
        libc::sigaction(libc::SIGTERM, &action, std::ptr::null_mut());
        libc::sigaction(libc::SIGINT, &action, std::ptr::null_mut());
    }
}

struct CliArgs {
    kind: BridgeKind,
    socket: Option<String>,
    home: Option<String>,
    agent_id: Option<String>,
}

fn take_value(args: &[String], idx: &mut usize, flag: &str) -> Result<String, String> {
    *idx += 1;
    args.get(*idx)
        .cloned()
        .ok_or_else(|| format!("{flag} requires a value"))
}

fn print_usage() {
    let _ = writeln!(
        io::stderr(),
        "usage: meiva-mcp-bridge --kind browser|computer [--socket PATH] [--home PATH] [--agent-id UUID]"
    );
}

fn parse_args(args: &[OsString]) -> Result<Option<CliArgs>, String> {
    let mut utf8_args = Vec::with_capacity(args.len());
    for raw in args {
        let s = raw
            .to_str()
            .ok_or_else(|| "CLI arguments must be valid UTF-8".to_string())?;
        utf8_args.push(s.to_string());
    }
    parse_args_utf8(&utf8_args)
}

fn parse_args_utf8(args: &[String]) -> Result<Option<CliArgs>, String> {
    let mut kind: Option<BridgeKind> = None;
    let mut socket: Option<String> = None;
    let mut home: Option<String> = None;
    let mut agent_id: Option<String> = None;
    let mut idx = 0;
    while idx < args.len() {
        let arg = args[idx].as_str();
        if let Some(val) = arg.strip_prefix("--kind=") {
            kind = Some(BridgeKind::parse(val)?);
        } else if let Some(val) = arg.strip_prefix("--socket=") {
            socket = Some(val.to_string());
        } else if let Some(val) = arg.strip_prefix("--home=") {
            home = Some(val.to_string());
        } else if let Some(val) = arg.strip_prefix("--agent-id=") {
            agent_id = Some(val.to_string());
        } else {
            match arg {
                "--kind" => kind = Some(BridgeKind::parse(&take_value(args, &mut idx, "--kind")?)?),
                "--socket" => socket = Some(take_value(args, &mut idx, "--socket")?),
                "--home" => home = Some(take_value(args, &mut idx, "--home")?),
                "--agent-id" => agent_id = Some(take_value(args, &mut idx, "--agent-id")?),
                "-h" | "--help" => {
                    print_usage();
                    return Ok(None);
                }
                other => return Err(format!("unknown argument: {other}")),
            }
        }
        idx += 1;
    }
    let Some(kind) = kind else {
        return Err("missing required flag --kind browser|computer".to_string());
    };
    Ok(Some(CliArgs {
        kind,
        socket,
        home,
        agent_id,
    }))
}

#[derive(Debug, PartialEq, Eq)]
enum ReadLineOutcome {
    Eof,
    Line(usize),
    TooLong,
}

fn drain_to_newline(reader: &mut impl BufRead, stop: &AtomicBool) -> io::Result<()> {
    loop {
        let available = match reader.fill_buf() {
            Ok(bytes) => bytes,
            Err(ref e) if e.kind() == io::ErrorKind::Interrupted => {
                if stop.load(Ordering::Acquire) {
                    return Ok(());
                }
                continue;
            }
            Err(e) => return Err(e),
        };
        if available.is_empty() {
            return Ok(());
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            reader.consume(pos + 1);
            return Ok(());
        }
        let take = available.len();
        reader.consume(take);
    }
}

fn read_bounded_line(
    reader: &mut impl BufRead,
    buf: &mut Vec<u8>,
    limit: usize,
    stop: &AtomicBool,
) -> io::Result<ReadLineOutcome> {
    buf.clear();
    loop {
        let available = match reader.fill_buf() {
            Ok(bytes) => bytes,
            Err(ref e) if e.kind() == io::ErrorKind::Interrupted => {
                if stop.load(Ordering::Acquire) {
                    return Ok(ReadLineOutcome::Eof);
                }
                continue;
            }
            Err(e) => return Err(e),
        };
        if available.is_empty() {
            return Ok(if buf.is_empty() {
                ReadLineOutcome::Eof
            } else {
                ReadLineOutcome::Line(buf.len())
            });
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if buf.len().saturating_add(take) > limit {
                reader.consume(take);
                buf.clear();
                buf.shrink_to(0);
                return Ok(ReadLineOutcome::TooLong);
            }
            buf.extend_from_slice(&available[..take]);
            reader.consume(take);
            return Ok(ReadLineOutcome::Line(buf.len()));
        }
        let take = available.len();
        if buf.len().saturating_add(take) > limit {
            reader.consume(take);
            buf.clear();
            buf.shrink_to(0);
            drain_to_newline(reader, stop)?;
            return Ok(ReadLineOutcome::TooLong);
        }
        buf.extend_from_slice(available);
        reader.consume(take);
    }
}

fn read_env_map() -> Result<BTreeMap<String, String>, String> {
    let mut env = BTreeMap::new();
    let watched = [
        "HOME",
        paths::CHROME_MCP_SOCKET_ENV,
        paths::COMPUTER_MCP_SOCKET_ENV,
        paths::HOST_SDK_SOCKET_ENV,
        paths::MEIVA_HOME_ENV,
        AGENT_ID_ENV,
    ];
    for (key, val) in std::env::vars_os() {
        let Some(k) = key.to_str() else {
            continue;
        };
        if watched.contains(&k) {
            let v = val
                .to_str()
                .ok_or_else(|| format!("environment variable {k} is not valid UTF-8"))?;
            env.insert(k.to_string(), v.to_string());
        }
    }
    Ok(env)
}

/// Write one reply line. A client that stopped reading leaves a full pipe, so termination must be
/// able to end the write as well, and no reply is begun after it.
fn write_json_line(
    writer: &mut impl Write,
    reply: &serde_json::Value,
    stop: &AtomicBool,
) -> io::Result<()> {
    let mut encoded =
        serde_json::to_vec(reply).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    encoded.push(b'\n');
    let mut rest = encoded.as_slice();
    while !rest.is_empty() {
        // Before the write: a signal that came during the call does not come again to interrupt it.
        if stop.load(Ordering::Acquire) {
            return Err(io::ErrorKind::Interrupted.into());
        }
        match writer.write(rest) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(n) => rest = &rest[n..],
            Err(ref e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    writer.flush()
}

fn serve_stdio_loop(
    reader: &mut impl BufRead,
    writer: &mut impl Write,
    server_name: &str,
    caller: &mut dyn DaemonCaller,
    limit: usize,
    stop: &AtomicBool,
) -> Result<(), String> {
    let mut line = Vec::new();
    while !stop.load(Ordering::Acquire) {
        let outcome = match read_bounded_line(reader, &mut line, limit, stop) {
            Ok(out) => out,
            Err(err) => return Err(format!("stdin read error: {err}")),
        };
        match outcome {
            ReadLineOutcome::Eof => break,
            ReadLineOutcome::TooLong => {
                let err_reply = json!({
                    "jsonrpc": "2.0",
                    "id": serde_json::Value::Null,
                    "error": {
                        "code": JSONRPC_PARSE_ERROR,
                        "message": format!("Parse error: line exceeded limit ({limit} bytes)")
                    }
                });
                if write_json_line(writer, &err_reply, stop).is_err() {
                    break;
                }
            }
            ReadLineOutcome::Line(_) => {
                if !line.iter().all(u8::is_ascii_whitespace) {
                    if let Some(reply) = handle_jsonrpc_line(&line, server_name, caller) {
                        if write_json_line(writer, &reply, stop).is_err() {
                            break;
                        }
                    }
                }
                if line.capacity() > 64 * 1024 {
                    line.clear();
                    line.shrink_to(0);
                }
            }
        }
    }
    Ok(())
}

fn run() -> Result<(), String> {
    install_signal_handlers();
    let raw_args: Vec<OsString> = std::env::args_os().skip(1).collect();
    let Some(args) = parse_args(&raw_args)? else {
        return Ok(());
    };
    let env = read_env_map()?;
    let socket_path = resolve_socket_path(
        args.kind,
        args.socket.as_deref(),
        args.home.as_deref(),
        &env,
    )?;
    let raw_agent = args
        .agent_id
        .or_else(|| env.get(AGENT_ID_ENV).filter(|s| !s.is_empty()).cloned());
    let agent_id = match raw_agent {
        Some(raw) => Some(parse_agent_uuid(&raw)?),
        None => None,
    };

    let mut link = ReconnectingLink::new(socket_path, args.kind, agent_id, CONNECT_TIMEOUT, &STOP);
    let server_name = args.kind.server_name();
    let stdin = io::stdin();
    let mut reader = BufReader::new(stdin.lock());
    // Not `io::Stdout`, whose buffer retries an interrupted write on its own.
    let stdout = io::stdout().as_fd().try_clone_to_owned();
    let mut writer = File::from(stdout.map_err(|err| format!("stdout: {err}"))?);
    let res = serve_stdio_loop(
        &mut reader,
        &mut writer,
        server_name,
        &mut link,
        LINE_LIMIT,
        &STOP,
    );
    link.close();
    res
}

fn main() {
    if let Err(err) = run() {
        let _ = writeln!(io::stderr(), "meiva-mcp-bridge: {err}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::ffi::OsStringExt;

    struct DummyCaller;
    impl DaemonCaller for DummyCaller {
        fn call(
            &mut self,
            _payload: serde_json::Map<String, serde_json::Value>,
        ) -> Result<serde_json::Value, String> {
            Ok(json!([]))
        }
    }

    #[test]
    fn oversized_line_returns_parse_error_and_keeps_serving() {
        let stop = AtomicBool::new(false);
        let mut input = vec![b'x'; 256];
        input.push(b'\n');
        input.extend_from_slice(br#"{"jsonrpc":"2.0","id":7,"method":"ping"}"#);
        input.push(b'\n');
        let mut reader = BufReader::with_capacity(16, input.as_slice());
        let mut out = Vec::new();
        serve_stdio_loop(&mut reader, &mut out, "chrome", &mut DummyCaller, 64, &stop).unwrap();
        let text = String::from_utf8(out).unwrap();
        let lines: Vec<serde_json::Value> = text
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[0]["error"]["code"], JSONRPC_PARSE_ERROR);
        assert_eq!(lines[1], json!({"jsonrpc": "2.0", "id": 7, "result": {}}));
    }

    #[test]
    fn binary_nul_and_non_utf8_cli_args_do_not_panic() {
        let bad_arg = vec![
            OsString::from("--kind"),
            OsString::from_vec(vec![0xff, 0xfe]),
        ];
        assert!(parse_args(&bad_arg).is_err());

        let stop = AtomicBool::new(false);
        let input: &[u8] = b"\x00\xff\xfe\n{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"ping\"}";
        let mut reader = BufReader::new(input);
        let mut out = Vec::new();
        serve_stdio_loop(
            &mut reader,
            &mut out,
            "chrome",
            &mut DummyCaller,
            1024,
            &stop,
        )
        .unwrap();
        let lines: Vec<serde_json::Value> = String::from_utf8(out)
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[0]["error"]["code"], JSONRPC_PARSE_ERROR);
        assert_eq!(lines[1]["result"], json!({}));
    }

    #[test]
    fn broken_stdout_exits_cleanly() {
        struct FailingWriter;
        impl Write for FailingWriter {
            fn write(&mut self, _buf: &[u8]) -> io::Result<usize> {
                Err(io::Error::from(io::ErrorKind::BrokenPipe))
            }
            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }
        let stop = AtomicBool::new(false);
        let input = br#"{"jsonrpc":"2.0","id":1,"method":"ping"}
"#;
        let mut reader = BufReader::new(&input[..]);
        let res = serve_stdio_loop(
            &mut reader,
            &mut FailingWriter,
            "chrome",
            &mut DummyCaller,
            1024,
            &stop,
        );
        assert!(res.is_ok());
    }

    #[test]
    fn a_reply_is_not_begun_after_termination() {
        /// The signal arrives during the call, as when `ReconnectingLink` gives up on it.
        struct TerminatedCaller<'a>(&'a AtomicBool);
        impl DaemonCaller for TerminatedCaller<'_> {
            fn call(
                &mut self,
                _payload: serde_json::Map<String, serde_json::Value>,
            ) -> Result<serde_json::Value, String> {
                self.0.store(true, Ordering::Release);
                Err("interrupted".to_string())
            }
        }
        /// Stands for a full pipe: a write would block, and no second signal comes to end it.
        struct FullPipe;
        impl Write for FullPipe {
            fn write(&mut self, _buf: &[u8]) -> io::Result<usize> {
                panic!("write after termination");
            }
            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }
        let stop = AtomicBool::new(false);
        let mut reader =
            BufReader::new(&b"{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\"}\n"[..]);
        let mut caller = TerminatedCaller(&stop);
        serve_stdio_loop(
            &mut reader,
            &mut FullPipe,
            "chrome",
            &mut caller,
            1024,
            &stop,
        )
        .unwrap();
        assert!(stop.load(Ordering::Acquire), "the daemon was not called");
        let err = write_json_line(&mut FullPipe, &json!({}), &stop).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::Interrupted);
    }
}
