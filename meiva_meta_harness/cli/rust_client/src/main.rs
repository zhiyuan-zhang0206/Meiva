//! `meiva`: single-entrypoint CLI binary.
//!
//! High-frequency local commands (`agents ls|status|timeline|send`, `machines`, `status`)
//! execute natively in milliseconds over local HTTP/1.1. Empty invocations, `--help`/`-h`,
//! unimplemented commands/subcommands, any unrecognized flag, and any value the native parser does
//! not take `exec` transparently into the same release's Python CLI (`MEIVA_PYTHON_CLI` or sibling
//! `.venv/bin/python -m meiva_meta_harness.cli`), so argparse is the one judge of usage errors.

mod commands;
mod config;
mod http;
mod interrupt;
mod passthrough;

use crate::commands::{
    cmd_agents_ls, cmd_agents_send, cmd_agents_status, cmd_agents_timeline, cmd_machines,
    cmd_status, parse_agent_target, AgentTarget,
};
use crate::config::Env;
use crate::passthrough::exec_passthrough;
use std::ffi::OsString;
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
        queue: bool,
        client_message_id: Option<String>,
        new_operation: bool,
    },
}

/// The value after a flag. `None` when nothing follows, or something argparse may take for a flag.
fn flag_value(args: &[String], idx: &mut usize) -> Option<String> {
    *idx += 1;
    args.get(*idx).filter(|v| !v.starts_with('-')).cloned()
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

fn parse_route(args: &[OsString]) -> Result<Route, String> {
    let mut utf8_args = Vec::with_capacity(args.len());
    for raw in args {
        let Some(s) = raw.to_str() else {
            return Ok(Route::Passthrough);
        };
        utf8_args.push(s.to_string());
    }
    parse_route_utf8(&utf8_args)
}

fn parse_route_utf8(args: &[String]) -> Result<Route, String> {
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
    let native = match sub.as_str() {
        "ls" => parse_agents_ls(&args[1..]),
        // Python has no such verb, so its usage errors are ours.
        "status" => return parse_agents_status(&args[1..]),
        "timeline" => parse_agents_timeline(&args[1..]),
        "send" => parse_agents_send(&args[1..]),
        _ => None,
    };
    Ok(native.unwrap_or(Route::Passthrough))
}

fn parse_agents_ls(args: &[String]) -> Option<Route> {
    let mut query = String::new();
    let mut limit: Option<usize> = None;
    let mut as_json = false;
    let mut idx = 0;
    while idx < args.len() {
        let arg = args[idx].as_str();
        if let Some(val) = arg.strip_prefix("--query=") {
            query = val.to_string();
        } else if let Some(val) = arg.strip_prefix("--limit=") {
            limit = Some(val.parse().ok()?);
        } else {
            match arg {
                "--query" => query = flag_value(args, &mut idx)?,
                "--limit" => limit = Some(flag_value(args, &mut idx)?.parse().ok()?),
                "--json" => as_json = true,
                _ => return None,
            }
        }
        idx += 1;
    }
    Some(Route::AgentsLs {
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
        target: parse_agent_target(&raw).map_err(|e| format!("meiva agents status: {e}"))?,
        as_json,
    })
}

fn parse_agents_timeline(args: &[String]) -> Option<Route> {
    let mut target: Option<AgentTarget> = None;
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
            limit = Some(val.parse().ok()?);
        } else {
            match arg {
                "--after" => after = Some(flag_value(args, &mut idx)?),
                "--before" => before = Some(flag_value(args, &mut idx)?),
                "--limit" => limit = Some(flag_value(args, &mut idx)?.parse().ok()?),
                other if target.is_none() => target = Some(parse_agent_target(other).ok()?),
                _ => return None,
            }
        }
        idx += 1;
    }
    Some(Route::AgentsTimeline {
        target: target?,
        after,
        before,
        limit,
    })
}

fn parse_agents_send(args: &[String]) -> Option<Route> {
    let mut positionals: Vec<String> = Vec::new();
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
                "--source" => source = flag_value(args, &mut idx)?,
                "--queue" => queue = true,
                "--client-message-id" => client_message_id = Some(flag_value(args, &mut idx)?),
                "--new-operation" => new_operation = true,
                "--" => {
                    positionals.extend_from_slice(&args[idx + 1..]);
                    break;
                }
                other if other.starts_with('-') => return None,
                other => positionals.push(other.to_string()),
            }
        }
        idx += 1;
    }
    let [target, content] = <[String; 2]>::try_from(positionals).ok()?;
    let key_length = client_message_id.as_ref().map(|id| id.chars().count());
    if source != "user"
        || key_length.is_some_and(|length| new_operation || !(1..=128).contains(&length))
    {
        return None;
    }
    Some(Route::AgentsSend {
        target: parse_agent_target(&target).ok()?,
        content,
        queue,
        client_message_id,
        new_operation,
    })
}

fn read_env() -> Env {
    let mut env = Env::new();
    for key in ["PATH", config::HOST_HOME_ENV, passthrough::PYTHON_CLI_ENV] {
        if let Some(value) = std::env::var_os(key) {
            env.insert(key.to_string(), value);
        }
    }
    // Like Python's `Path.home()`: `HOME`, else the account's home directory. Rust before 1.87 calls
    // this deprecated, for its behavior on Windows only.
    #[allow(deprecated)]
    let home = std::env::home_dir();
    if let Some(home) = home {
        env.insert("HOME".to_string(), home.into_os_string());
    }
    env
}

fn run(route: Route, args: &[OsString], env: &Env) -> Result<i32, String> {
    let (command, result) = match route {
        Route::Passthrough => {
            let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("meiva"));
            let argv0 = std::env::args_os().next().map(PathBuf::from);
            return Err(exec_passthrough(&exe, argv0.as_deref(), args, env));
        }
        Route::Status { as_json } => ("status", cmd_status(env, as_json)),
        Route::Machines { as_json } => ("machines", cmd_machines(env, as_json)),
        Route::AgentsLs {
            query,
            limit,
            as_json,
        } => ("agents", cmd_agents_ls(env, &query, limit, as_json)),
        Route::AgentsStatus { target, as_json } => {
            ("agents", cmd_agents_status(env, &target, as_json))
        }
        Route::AgentsTimeline {
            target,
            after,
            before,
            limit,
        } => (
            "agents",
            cmd_agents_timeline(env, &target, after.as_deref(), before.as_deref(), limit),
        ),
        Route::AgentsSend {
            target,
            content,
            queue,
            client_message_id,
            new_operation,
        } => (
            "agents",
            cmd_agents_send(
                env,
                &target,
                &content,
                queue,
                client_message_id.as_deref(),
                new_operation,
            ),
        ),
    };
    result.map_err(|reason| format!("meiva {command}: {reason}"))
}

fn main() {
    // Rust ignores SIGPIPE, and a write to a reader that has left then fails. Like any Unix tool,
    // `meiva ... | head` ends quietly instead. Sockets do not raise it.
    // Safety: no other thread runs yet, and the default action is always a valid one.
    unsafe {
        libc::signal(libc::SIGPIPE, libc::SIG_DFL);
    }
    let args: Vec<OsString> = std::env::args_os().skip(1).collect();
    let (code, error) = match parse_route(&args) {
        Err(usage) => (2, usage),
        Ok(route) => match run(route, &args, &read_env()) {
            Ok(code) => std::process::exit(code),
            Err(error) => (1, error),
        },
    };
    let _ = writeln!(io::stderr(), "{error}");
    std::process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::ffi::OsStringExt;

    fn s(items: &[&str]) -> Vec<OsString> {
        items.iter().map(OsString::from).collect()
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

    #[test]
    fn non_utf8_and_late_unknown_flags_route_to_passthrough() {
        let non_utf8 = vec![
            OsString::from("agents"),
            OsString::from("ls"),
            OsString::from("--query"),
            OsString::from_vec(vec![0xff, 0xfe, 0x80]),
        ];
        assert!(matches!(
            parse_route(&non_utf8).unwrap(),
            Route::Passthrough
        ));

        assert!(matches!(
            parse_route(&s(&["agents", "ls", "--limit=notanint", "--future"])).unwrap(),
            Route::Passthrough
        ));
        assert!(matches!(
            parse_route(&s(&["agents", "status", "invalid-target", "--help"])).unwrap(),
            Route::Passthrough
        ));
        assert!(matches!(
            parse_route(&s(&["agents", "timeline", "bad", "--unknown"])).unwrap(),
            Route::Passthrough
        ));
        assert!(matches!(
            parse_route(&s(&["agents", "send", "bad", "msg", "--help"])).unwrap(),
            Route::Passthrough
        ));
    }

    mod proptests {
        use super::*;
        use proptest::prelude::*;

        fn arb_os_string() -> impl Strategy<Value = OsString> {
            prop_oneof![
                prop::collection::vec(any::<u8>(), 0..64).prop_map(OsString::from_vec),
                prop_oneof![
                    Just(""),
                    Just("--"),
                    Just("-h"),
                    Just("--help"),
                    Just("--json"),
                    Just("--query"),
                    Just("--limit"),
                    Just("--after"),
                    Just("--before"),
                    Just("--source"),
                    Just("--queue"),
                    Just("--client-message-id"),
                    Just("--new-operation"),
                    Just("--unknown"),
                    Just("status"),
                    Just("machines"),
                    Just("agents"),
                    Just("ls"),
                    Just("timeline"),
                    Just("send"),
                    Just("7"),
                    Just("0"),
                ]
                .prop_map(OsString::from),
            ]
        }

        proptest! {
            #![proptest_config(ProptestConfig::with_cases(512))]

            #[test]
            fn arbitrary_argv_never_panics_and_unknown_passes_through(
                argv in prop::collection::vec(arb_os_string(), 0..10),
                giant_len in 0usize..100_000,
            ) {
                let _ = parse_route(&argv);
                let mut with_giant = argv.clone();
                with_giant.push(OsString::from("x".repeat(giant_len.min(16_384))));
                let res = parse_route(&with_giant);
                if let Ok(route) = res {
                    // Any extra giant unknown token must not silently parse as Status/Machines.
                    if matches!(argv.first().and_then(|a| a.to_str()), Some("status" | "machines")) {
                        prop_assert!(matches!(route, Route::Passthrough));
                    }
                }
            }

            #[test]
            fn unknown_first_command_always_passes_through(
                first in "[a-z_-]{1,20}".prop_filter("not hot cmd", |s| !matches!(s.as_str(), "status" | "machines" | "agents")),
                rest in prop::collection::vec(arb_os_string(), 0..6),
            ) {
                let mut argv = vec![OsString::from(first)];
                argv.extend(rest);
                prop_assert!(matches!(parse_route(&argv).unwrap(), Route::Passthrough));
            }
        }
    }
}
