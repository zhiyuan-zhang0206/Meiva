//! CLI entrypoint for the `meiva-host-root` daemon.

use std::env;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use meiva_host_root::config::{load_root_config, resolve_host_home};
use meiva_host_root::fs_ops::{read_symlink_target, resolve_path};
use meiva_host_root::lifecycle::{
    FakeHostProber, FakeStageBuilder, HostProber, HttpHostProber, RootRuntime, StageBuilder,
    SystemClock, UnconfiguredStageBuilder,
};
use meiva_host_root::plist::{discover_bridges, find_installed};
use meiva_host_root::server::RootServer;
use meiva_host_root::supervisor::{
    FakeSupervisor, LaunchdSupervisor, ServiceSupervisor, SystemdSupervisor,
};
use meiva_host_root::wire::DEFAULT_MAX_ARCHIVE_BYTES;

static SHUTDOWN: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_sig: libc::c_int) {
    SHUTDOWN.store(true, Ordering::SeqCst);
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SupervisorKind {
    Launchd,
    Systemd,
    Fake,
}

#[derive(Debug)]
struct CliArgs {
    host_home: Option<PathBuf>,
    user_home: Option<PathBuf>,
    host: Option<String>,
    port: Option<u16>,
    agents_dir: Option<PathBuf>,
    supervisor: SupervisorKind,
    fake_delay_ms: u64,
    max_archive_bytes: u64,
    version: bool,
}

fn default_supervisor() -> SupervisorKind {
    if cfg!(target_os = "macos") {
        SupervisorKind::Launchd
    } else {
        SupervisorKind::Systemd
    }
}

fn next_arg(args: &mut impl Iterator<Item = String>, flag: &str) -> Result<String, String> {
    args.next()
        .ok_or_else(|| format!("missing value for {flag}"))
}

fn parse_args() -> Result<CliArgs, String> {
    let mut parsed = CliArgs {
        host_home: None,
        user_home: None,
        host: None,
        port: None,
        agents_dir: None,
        supervisor: default_supervisor(),
        fake_delay_ms: 0,
        max_archive_bytes: DEFAULT_MAX_ARCHIVE_BYTES,
        version: false,
    };
    let mut iter = env::args().skip(1);
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--version" => parsed.version = true,
            "--host-home" => {
                parsed.host_home = Some(PathBuf::from(next_arg(&mut iter, "--host-home")?))
            }
            "--user-home" => {
                parsed.user_home = Some(PathBuf::from(next_arg(&mut iter, "--user-home")?))
            }
            "--host" => parsed.host = Some(next_arg(&mut iter, "--host")?),
            "--port" => {
                let raw = next_arg(&mut iter, "--port")?;
                parsed.port = Some(
                    raw.parse::<u16>()
                        .map_err(|_| format!("invalid --port: {raw:?}"))?,
                );
            }
            "--agents-dir" => {
                parsed.agents_dir = Some(PathBuf::from(next_arg(&mut iter, "--agents-dir")?));
            }
            "--supervisor" => {
                let raw = next_arg(&mut iter, "--supervisor")?;
                parsed.supervisor = match raw.as_str() {
                    "launchd" => SupervisorKind::Launchd,
                    "systemd" => SupervisorKind::Systemd,
                    "fake" => SupervisorKind::Fake,
                    _ => {
                        return Err(format!(
                            "invalid --supervisor {raw:?}: expected launchd|systemd|fake"
                        ))
                    }
                };
            }
            "--fake-delay-ms" => {
                let raw = next_arg(&mut iter, "--fake-delay-ms")?;
                parsed.fake_delay_ms = raw
                    .parse::<u64>()
                    .map_err(|_| format!("invalid --fake-delay-ms: {raw:?}"))?;
            }
            "--max-archive-bytes" => {
                let raw = next_arg(&mut iter, "--max-archive-bytes")?;
                parsed.max_archive_bytes = raw
                    .parse::<u64>()
                    .map_err(|_| format!("invalid --max-archive-bytes: {raw:?}"))?;
            }
            "--help" | "-h" => {
                println!(
                    "meiva-host-root [--host-home PATH] [--user-home PATH] [--host ADDR] [--port PORT] [--agents-dir PATH] [--supervisor launchd|systemd|fake] [--fake-delay-ms MS] [--max-archive-bytes BYTES] [--version]"
                );
                std::process::exit(0);
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok(parsed)
}

fn non_empty_env(name: &str) -> Option<String> {
    env::var(name)
        .ok()
        .map(|v| v.trim().to_owned())
        .filter(|v| !v.is_empty())
}

fn build_backends(
    kind: SupervisorKind,
    host_home: &std::path::Path,
    agents_dir: &std::path::Path,
    local_port: u16,
    web_port: u16,
    uid: u32,
) -> (
    Arc<dyn ServiceSupervisor>,
    Arc<dyn HostProber>,
    Arc<dyn StageBuilder>,
) {
    match kind {
        SupervisorKind::Launchd => (
            Arc::new(LaunchdSupervisor),
            Arc::new(HttpHostProber),
            Arc::new(UnconfiguredStageBuilder),
        ),
        SupervisorKind::Systemd => (
            Arc::new(SystemdSupervisor),
            Arc::new(HttpHostProber),
            Arc::new(UnconfiguredStageBuilder),
        ),
        SupervisorKind::Fake => {
            let fake = Arc::new(FakeSupervisor::new(host_home.to_path_buf()));
            let cur_name = read_symlink_target(&host_home.join("current"))
                .and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()));
            let installed = find_installed(agents_dir, host_home, uid);
            for one in &installed.services {
                let ports = match one.kind.as_str() {
                    "host" => vec![local_port],
                    "web" => vec![one.web_port.unwrap_or(web_port)],
                    _ => Vec::new(),
                };
                let _ = fake.seed_running(&one.service.label, cur_name.as_deref(), ports);
            }
            for bridge in discover_bridges(agents_dir).units {
                let _ = fake.seed_running(&bridge.label, None, Vec::new());
            }
            (
                fake,
                Arc::new(FakeHostProber::new(host_home.to_path_buf())),
                Arc::new(FakeStageBuilder),
            )
        }
    }
}

fn run() -> Result<(), String> {
    let args = parse_args()?;
    if args.version {
        let sha = option_env!("MEIVA_ROOT_SHA").unwrap_or("dev");
        println!("meiva-host-root {} ({sha})", env!("CARGO_PKG_VERSION"));
        return Ok(());
    }
    let user_home = match args.user_home {
        Some(p) => resolve_path(&p),
        None => non_empty_env("HOME")
            .map(|h| resolve_path(&PathBuf::from(h)))
            .ok_or_else(|| "HOME is not set and --user-home was not provided".to_owned())?,
    };
    let host_home = resolve_host_home(
        args.host_home,
        non_empty_env("MEIVA_NODE_HOME").as_deref(),
        &user_home,
    )?;
    let config = load_root_config(&host_home, &user_home, args.agents_dir)?;
    let bind_host = args.host.unwrap_or_else(|| config.bind_host.clone());
    let bind_port = args.port.unwrap_or(config.root_port);
    let uid = unsafe { libc::geteuid() };
    let (supervisor, prober, stage_builder) = build_backends(
        args.supervisor,
        &config.host_home,
        &config.agents_dir,
        config.local_port,
        config.web_port,
        uid,
    );
    let runtime = Arc::new(RootRuntime {
        config,
        supervisor,
        prober,
        clock: Arc::new(SystemClock::default()),
        stage_builder,
        uid,
        root_pid: std::process::id(),
        root_sha: option_env!("MEIVA_ROOT_SHA").map(str::to_owned),
        op_delay: Duration::from_millis(args.fake_delay_ms),
    });
    let bind_addr = if bind_host.contains(':') && !bind_host.starts_with('[') {
        format!("[{bind_host}]:{bind_port}")
    } else {
        format!("{bind_host}:{bind_port}")
    };
    let server = RootServer::bind(&bind_addr, runtime, args.max_archive_bytes)?;

    unsafe {
        let _ = libc::signal(
            libc::SIGINT,
            handle_signal as *const () as libc::sighandler_t,
        );
        let _ = libc::signal(
            libc::SIGTERM,
            handle_signal as *const () as libc::sighandler_t,
        );
    }
    while !SHUTDOWN.load(Ordering::SeqCst) {
        std::thread::sleep(Duration::from_millis(50));
    }
    server.shutdown();
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("meiva-host-root: {err}");
            ExitCode::FAILURE
        }
    }
}
