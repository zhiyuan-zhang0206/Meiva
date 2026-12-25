//! `meiva`: single-entrypoint CLI binary.
//!
//! High-frequency local commands (`agents ls|status|timeline|send`, `machines`, `status`)
//! execute natively in milliseconds over loopback HTTP/1.1. Empty invocations, `--help`/`-h`,
//! unimplemented commands/subcommands, and any unrecognized flag `exec` transparently into the
//! same release's Python CLI (`MEIVA_PYTHON_CLI` or sibling `.venv/bin/python -m meiva_meta_harness.cli`).

mod commands;
mod config;
mod http;
mod passthrough;

use crate::commands::{
    cmd_agents_ls, cmd_agents_send, cmd_agents_status, cmd_agents_timeline, cmd_machines,
    cmd_status, parse_agent_target, AgentTarget,
};
use crate::passthrough::exec_passthrough;
use std::collections::BTreeMap;
use std::io::{self, Write};
use std::path::PathBuf;

#[derive(Debug)]
enum Route {
    Passthrough,
    Status {
        as_json: bool,
    },
    Machines {
        as_json: bool,
    },
    AgentsLs {
        query: String,
        limit: Option<usize>,
        as_json: bool,
    },
    AgentsStatus {
        target: AgentTarget,
        as_json: bool,
    },
    AgentsTimeline {
        target: AgentTarget,
        after: Option<String>,
        before: Option<String>,
        limit: Option<usize>,
    },
    AgentsSend {
        target: AgentTarget,
        content: String,
        source: String,
        queue: bool,
        client_message_id: Option<String>,
        new_operation: bool,
    },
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

fn parse_json_only(args: &[String]) -> Option<bool> {
    let mut as_json = false;
    for arg in args {
        match arg.as_str() {
            "--json" => as_json = true,
            _ => return None,
        }
    }
    Some(as_json)
}

fn parse_route(args: &[String]) -> Result<Route, String> {
    let Some(first) = args.first() else {
        return Ok(Route::Passthrough);
    };
    match first.as_str() {
        "status" => Ok(match parse_json_only(&args[1..]) {
            Some(as_json) => Route::Status { as_json },
            None => Route::Passthrough,
        }),
        "machines" => Ok(match parse_json_only(&args[1..]) {
            Some(as_json) => Route::Machines { as_json },
            None => Route::Passthrough,
        }),
        "agents" => parse_agents_route(&args[1..]),
        _ => Ok(Route::Passthrough),
    }
}

fn parse_agents_route(args: &[String]) -> Result<Route, String> {
    let Some(sub) = args.first() else {
        return Ok(Route::Passthrough);
    };
    match sub.as_str() {
        "ls" => parse_agents_ls(&args[1..]),
        "status" => parse_agents_status(&args[1..]),
        "timeline" => parse_agents_timeline(&args[1..]),
        "send" => parse_agents_send(&args[1..]),
        _ => Ok(Route::Passthrough),
    }
}

fn parse_agents_ls(args: &[String]) -> Result<Route, String> {
    let mut query = String::new();
    let mut limit = None;
    let mut as_json = false;
    let mut idx = 0;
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
                _ => return Ok(Route::Passthrough),
            }
        }
        idx += 1;
    }
    Ok(Route::AgentsLs {
        query,
        limit,
        as_json,
    })
}

fn parse_agents_status(args: &[String]) -> Result<Route, String> {
    let mut target_raw: Option<String> = None;
    let mut as_json = false;
    for arg in args {
        match arg.as_str() {
            "--json" => as_json = true,
            other if !other.starts_with('-') && target_raw.is_none() => {
                target_raw = Some(other.to_string())
            }
            _ => return Ok(Route::Passthrough),
        }
    }
    let Some(raw) = target_raw else {
        return Ok(Route::Passthrough);
    };
    Ok(Route::AgentsStatus {
        target: parse_agent_target(&raw)?,
        as_json,
    })
}

fn parse_agents_timeline(args: &[String]) -> Result<Route, String> {
    let mut target_raw: Option<String> = None;
    let mut after: Option<String> = None;
    let mut before: Option<String> = None;
    let mut limit: Option<usize> = None;
    let mut idx = 0;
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
                _ => return Ok(Route::Passthrough),
            }
        }
        idx += 1;
    }
    let Some(raw) = target_raw else {
        return Ok(Route::Passthrough);
    };
    Ok(Route::AgentsTimeline {
        target: parse_agent_target(&raw)?,
        after,
        before,
        limit,
    })
}

fn parse_agents_send(args: &[String]) -> Result<Route, String> {
    let mut target_raw: Option<String> = None;
    let mut content: Option<String> = None;
    let mut source = "user".to_string();
    let mut queue = false;
    let mut client_message_id: Option<String> = None;
    let mut new_operation = false;
    let mut idx = 0;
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
                    client_message_id = Some(take_value(args, &mut idx, "--client-message-id")?)
                }
                "--new-operation" => new_operation = true,
                "--" => {
                    for rest in &args[idx + 1..] {
                        if target_raw.is_none() {
                            target_raw = Some(rest.clone());
                        } else if content.is_none() {
                            content = Some(rest.clone());
                        } else {
                            return Ok(Route::Passthrough);
                        }
                    }
                    break;
                }
                other if target_raw.is_none() && !other.starts_with('-') => {
                    target_raw = Some(other.to_string())
                }
                other if target_raw.is_some() && content.is_none() && !other.starts_with('-') => {
                    content = Some(other.to_string())
                }
                _ => return Ok(Route::Passthrough),
            }
        }
        idx += 1;
    }
    let (Some(raw), Some(text)) = (target_raw, content) else {
        return Ok(Route::Passthrough);
    };
    Ok(Route::AgentsSend {
        target: parse_agent_target(&raw)?,
        content: text,
        source,
        queue,
        client_message_id,
        new_operation,
    })
}

fn dispatch(args: &[String], env: &BTreeMap<String, String>) -> Result<i32, String> {
    match parse_route(args)? {
        Route::Passthrough => {
            let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("meiva"));
            let argv0 = std::env::args_os().next().map(PathBuf::from);
            Err(exec_passthrough(&exe, argv0.as_deref(), args, env))
        }
        Route::Status { as_json } => cmd_status(env, as_json),
        Route::Machines { as_json } => cmd_machines(env, as_json),
        Route::AgentsLs {
            query,
            limit,
            as_json,
        } => cmd_agents_ls(env, &query, limit, as_json),
        Route::AgentsStatus { target, as_json } => cmd_agents_status(env, &target, as_json),
        Route::AgentsTimeline {
            target,
            after,
            before,
            limit,
        } => cmd_agents_timeline(env, &target, after.as_deref(), before.as_deref(), limit),
        Route::AgentsSend {
            target,
            content,
            source,
            queue,
            client_message_id,
            new_operation,
        } => cmd_agents_send(
            env,
            &target,
            &content,
            &source,
            queue,
            client_message_id.as_deref(),
            new_operation,
        ),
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

#[cfg(test)]
mod tests {
    use super::*;

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|x| (*x).to_string()).collect()
    }

    #[test]
    fn routes_cold_help_and_unknown_flags_to_passthrough() {
        for argv in [
            &[][..],
            &["--help"],
            &["-h"],
            &["fleet", "status"],
            &["root", "status"],
            &["schedules", "ls"],
            &["agents"],
            &["agents", "--help"],
            &["agents", "label", "7", "hi"],
            &["agents", "ls", "--help"],
            &["agents", "ls", "--future-flag"],
            &["agents", "timeline", "7", "--unknown"],
            &["agents", "send", "7", "hi", "--attachment", "x"],
            &["status", "--unknown"],
            &["machines", "--help"],
            &["agents", "status", "7", "--verbose"],
        ] {
            assert!(
                matches!(parse_route(&s(argv)).unwrap(), Route::Passthrough),
                "expected passthrough for {argv:?}"
            );
        }
    }

    #[test]
    fn routes_supported_hot_paths_natively() {
        assert!(matches!(
            parse_route(&s(&["agents", "ls", "--query", "a", "--limit=5", "--json"])).unwrap(),
            Route::AgentsLs {
                limit: Some(5),
                as_json: true,
                ..
            }
        ));
        assert!(matches!(
            parse_route(&s(&["agents", "status", "7", "--json"])).unwrap(),
            Route::AgentsStatus { as_json: true, .. }
        ));
        assert!(matches!(
            parse_route(&s(&["agents", "timeline", "7", "--after", "3"])).unwrap(),
            Route::AgentsTimeline { .. }
        ));
        assert!(matches!(
            parse_route(&s(&["agents", "send", "7", "hi", "--new-operation"])).unwrap(),
            Route::AgentsSend {
                new_operation: true,
                ..
            }
        ));
        assert!(matches!(
            parse_route(&s(&["status", "--json"])).unwrap(),
            Route::Status { as_json: true }
        ));
        assert!(matches!(
            parse_route(&s(&["machines"])).unwrap(),
            Route::Machines { as_json: false }
        ));
    }
}
