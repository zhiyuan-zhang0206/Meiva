//! `meiva-mcp-bridge`: lightweight static stdio MCP JSON-RPC bridge forwarding to the
//! per-machine browser or computer Unix-socket daemon.

mod paths;
mod protocol;
mod socket_link;

use crate::paths::{parse_agent_uuid, resolve_socket_path, BridgeKind, AGENT_ID_ENV};
use crate::protocol::handle_jsonrpc_line;
use crate::socket_link::{ReconnectingLink, CONNECT_TIMEOUT, LINE_LIMIT};
use std::collections::BTreeMap;
use std::io::{self, BufRead, BufReader, Write};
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

fn parse_args(args: &[String]) -> Result<Option<CliArgs>, String> {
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

fn read_bounded_line(reader: &mut impl BufRead, buf: &mut Vec<u8>) -> io::Result<usize> {
    buf.clear();
    loop {
        let available = match reader.fill_buf() {
            Ok(bytes) => bytes,
            Err(ref e) if e.kind() == io::ErrorKind::Interrupted => {
                if STOP.load(Ordering::Acquire) {
                    return Ok(0);
                }
                continue;
            }
            Err(e) => return Err(e),
        };
        if available.is_empty() {
            return Ok(buf.len());
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if buf.len().saturating_add(take) > LINE_LIMIT {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "stdin line exceeded limit",
                ));
            }
            buf.extend_from_slice(&available[..take]);
            reader.consume(take);
            return Ok(buf.len());
        }
        let take = available.len();
        if buf.len().saturating_add(take) > LINE_LIMIT {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "stdin line exceeded limit",
            ));
        }
        buf.extend_from_slice(available);
        reader.consume(take);
    }
}

fn run() -> Result<(), String> {
    install_signal_handlers();
    let raw_args: Vec<String> = std::env::args().skip(1).collect();
    let Some(args) = parse_args(&raw_args)? else {
        return Ok(());
    };
    let env: BTreeMap<String, String> = std::env::vars().collect();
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
    let stdout = io::stdout();
    let mut writer = io::BufWriter::new(stdout.lock());
    let mut line = Vec::new();

    while !STOP.load(Ordering::Acquire) {
        let n = match read_bounded_line(&mut reader, &mut line) {
            Ok(count) => count,
            Err(err) => {
                link.close();
                return Err(format!("stdin read error: {err}"));
            }
        };
        if n == 0 {
            break;
        }
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        if let Some(reply) = handle_jsonrpc_line(&line, server_name, &mut link) {
            let mut encoded = serde_json::to_vec(&reply).map_err(|e| e.to_string())?;
            encoded.push(b'\n');
            if writer.write_all(&encoded).is_err() || writer.flush().is_err() {
                break;
            }
        }
    }
    link.close();
    Ok(())
}

fn main() {
    if let Err(err) = run() {
        let _ = writeln!(io::stderr(), "meiva-mcp-bridge: {err}");
        std::process::exit(1);
    }
}
