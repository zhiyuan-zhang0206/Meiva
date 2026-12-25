//! `meiva-fast`: millisecond-startup static CLI client for local Host and `meiva-root` HTTP APIs.

mod commands;
mod config;
mod http;

use crate::commands::{
    cmd_agents_ls, cmd_agents_send, cmd_agents_status, cmd_agents_timeline, cmd_machines,
    cmd_status, parse_agent_target,
};
use std::collections::BTreeMap;
use std::io::{self, Write};

fn print_usage() {
    let _ = writeln!(
        io::stderr(),
        "usage:\n  meiva-fast agents ls [--query TEXT] [--limit N] [--json]\n  meiva-fast agents status <id> [--json]\n  meiva-fast agents timeline <id> [--after SEQ | --before SEQ] [--limit N]\n  meiva-fast agents send <id> <text> [--source user] [--queue] [--client-message-id KEY | --new-operation]\n  meiva-fast machines [--json]\n  meiva-fast status [--json]"
    );
}

fn take_value(args: &[String], idx: &mut usize, flag: &str) -> Result<String, String> {
    *idx += 1;
    args.get(*idx)
        .cloned()
        .ok_or_else(|| format!("{flag} requires a value"))
}

fn parse_usize_flag(raw: &str, flag: &str) -> Result<usize, String> {
    raw.parse::<usize>()
        .map_err(|_| format!("invalid integer for {flag}: {raw:?}"))
}

fn dispatch(args: &[String], env: &BTreeMap<String, String>) -> Result<i32, String> {
    if args.is_empty() || matches!(args[0].as_str(), "-h" | "--help") {
        print_usage();
        return Ok(if args.is_empty() { 2 } else { 0 });
    }
    match args[0].as_str() {
        "status" => {
            let mut as_json = false;
            for arg in &args[1..] {
                match arg.as_str() {
                    "--json" => as_json = true,
                    "-h" | "--help" => {
                        print_usage();
                        return Ok(0);
                    }
                    other => return Err(format!("unknown argument: {other}")),
                }
            }
            cmd_status(env, as_json)
        }
        "machines" => {
            let mut as_json = false;
            for arg in &args[1..] {
                match arg.as_str() {
                    "--json" => as_json = true,
                    "-h" | "--help" => {
                        print_usage();
                        return Ok(0);
                    }
                    other => return Err(format!("unknown argument: {other}")),
                }
            }
            cmd_machines(env, as_json)
        }
        "agents" => dispatch_agents(&args[1..], env),
        other => Err(format!("unknown command: {other}")),
    }
}

fn dispatch_agents(args: &[String], env: &BTreeMap<String, String>) -> Result<i32, String> {
    if args.is_empty() || matches!(args[0].as_str(), "-h" | "--help") {
        print_usage();
        return Ok(if args.is_empty() { 2 } else { 0 });
    }
    match args[0].as_str() {
        "ls" => {
            let mut query = String::new();
            let mut limit = None;
            let mut as_json = false;
            let mut idx = 1;
            while idx < args.len() {
                let arg = args[idx].as_str();
                if let Some(val) = arg.strip_prefix("--query=") {
                    query = val.to_string();
                } else if let Some(val) = arg.strip_prefix("--limit=") {
                    limit = Some(parse_usize_flag(val, "--limit")?);
                } else {
                    match arg {
                        "--query" => query = take_value(args, &mut idx, "--query")?,
                        "--limit" => {
                            limit = Some(parse_usize_flag(
                                &take_value(args, &mut idx, "--limit")?,
                                "--limit",
                            )?)
                        }
                        "--json" => as_json = true,
                        other => return Err(format!("unknown argument: {other}")),
                    }
                }
                idx += 1;
            }
            cmd_agents_ls(env, &query, limit, as_json)
        }
        "status" => {
            let mut target_raw: Option<String> = None;
            let mut as_json = false;
            for arg in &args[1..] {
                match arg.as_str() {
                    "--json" => as_json = true,
                    other if !other.starts_with('-') && target_raw.is_none() => {
                        target_raw = Some(other.to_string())
                    }
                    other => return Err(format!("unknown argument: {other}")),
                }
            }
            let raw = target_raw.ok_or_else(|| "missing agent <id>".to_string())?;
            let target = parse_agent_target(&raw)?;
            cmd_agents_status(env, &target, as_json)
        }
        "timeline" => {
            let mut target_raw: Option<String> = None;
            let mut after: Option<String> = None;
            let mut before: Option<String> = None;
            let mut limit: Option<usize> = None;
            let mut idx = 1;
            while idx < args.len() {
                let arg = args[idx].as_str();
                if let Some(val) = arg.strip_prefix("--after=") {
                    after = Some(val.to_string());
                } else if let Some(val) = arg.strip_prefix("--before=") {
                    before = Some(val.to_string());
                } else if let Some(val) = arg.strip_prefix("--limit=") {
                    limit = Some(parse_usize_flag(val, "--limit")?);
                } else {
                    match arg {
                        "--after" => after = Some(take_value(args, &mut idx, "--after")?),
                        "--before" => before = Some(take_value(args, &mut idx, "--before")?),
                        "--limit" => {
                            limit = Some(parse_usize_flag(
                                &take_value(args, &mut idx, "--limit")?,
                                "--limit",
                            )?)
                        }
                        other if !other.starts_with('-') && target_raw.is_none() => {
                            target_raw = Some(other.to_string())
                        }
                        other => return Err(format!("unknown argument: {other}")),
                    }
                }
                idx += 1;
            }
            let raw = target_raw.ok_or_else(|| "missing agent <id>".to_string())?;
            let target = parse_agent_target(&raw)?;
            cmd_agents_timeline(env, &target, after.as_deref(), before.as_deref(), limit)
        }
        "send" => {
            let mut target_raw: Option<String> = None;
            let mut content: Option<String> = None;
            let mut source = "user".to_string();
            let mut queue = false;
            let mut client_message_id: Option<String> = None;
            let mut new_operation = false;
            let mut idx = 1;
            while idx < args.len() {
                let arg = args[idx].as_str();
                if let Some(val) = arg.strip_prefix("--source=") {
                    source = val.to_string();
                } else if let Some(val) = arg.strip_prefix("--client-message-id=") {
                    client_message_id = Some(val.to_string());
                } else {
                    match arg {
                        "--source" => source = take_value(args, &mut idx, "--source")?,
                        "--queue" => queue = true,
                        "--client-message-id" => {
                            client_message_id =
                                Some(take_value(args, &mut idx, "--client-message-id")?)
                        }
                        "--new-operation" => new_operation = true,
                        "--" => {
                            for rest in &args[idx + 1..] {
                                if target_raw.is_none() {
                                    target_raw = Some(rest.clone());
                                } else if content.is_none() {
                                    content = Some(rest.clone());
                                } else {
                                    return Err(format!("unexpected positional argument: {rest}"));
                                }
                            }
                            break;
                        }
                        other if target_raw.is_none() && !other.starts_with('-') => {
                            target_raw = Some(other.to_string())
                        }
                        other
                            if target_raw.is_some()
                                && content.is_none()
                                && !other.starts_with('-') =>
                        {
                            content = Some(other.to_string())
                        }
                        other => return Err(format!("unknown argument: {other}")),
                    }
                }
                idx += 1;
            }
            let raw = target_raw.ok_or_else(|| "missing agent <id>".to_string())?;
            let text = content.ok_or_else(|| "missing message <text>".to_string())?;
            let target = parse_agent_target(&raw)?;
            cmd_agents_send(
                env,
                &target,
                &text,
                &source,
                queue,
                client_message_id.as_deref(),
                new_operation,
            )
        }
        other => Err(format!("unknown agents subcommand: {other}")),
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let env: BTreeMap<String, String> = std::env::vars().collect();
    match dispatch(&args, &env) {
        Ok(code) => std::process::exit(code),
        Err(err) => {
            let _ = writeln!(io::stderr(), "{err}");
            std::process::exit(1);
        }
    }
}
