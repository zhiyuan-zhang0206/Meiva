//! CLI entrypoint for the `meiva-host-root` daemon.

use std::env;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use meiva_host_root::config::{capture_root_sha, load_root_config, resolve_host_home, RootConfig};
use meiva_host_root::fs_ops::{read_symlink_target, resolve_path};
use meiva_host_root::host_units::{
    FakeUnitRenderer, LaunchdPermissionsHelperConverger, NoopPermissionsHelperConverger,
    PermissionsHelperConverger, ReleaseUnitRenderer, SubprocessUnitRenderer,
};
use meiva_host_root::lifecycle::{
    FakeHostProber, HostProber, HttpHostProber, RootRuntime, SystemClock,
};
use meiva_host_root::plist::{discover_bridges, find_installed};
use meiva_host_root::server::RootServer;
use meiva_host_root::stage_builder::{
    FakeStageBuilder, StageBuilder, SubprocessStageBuilder, DEFAULT_STAGE_TIMEOUT,
};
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
    stage_command: Option<PathBuf>,
    bootstrap_python: Option<PathBuf>,
    stage_timeout_s: u64,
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
    let args = env::args_os()
        .skip(1)
        .map(|raw| {
            raw.into_string()
                .map_err(|raw| format!("argument is not valid UTF-8: {raw:?}"))
        })
        .collect::<Result<Vec<String>, String>>()?;
    let mut parsed = CliArgs {
        host_home: None,
        user_home: None,
        host: None,
        port: None,
        agents_dir: None,
        supervisor: default_supervisor(),
        fake_delay_ms: 0,
        max_archive_bytes: DEFAULT_MAX_ARCHIVE_BYTES,
        stage_command: None,
        bootstrap_python: None,
        stage_timeout_s: DEFAULT_STAGE_TIMEOUT.as_secs(),
        version: false,
    };
    let mut iter = args.into_iter();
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
            "--stage-command" => {
                parsed.stage_command = Some(PathBuf::from(next_arg(&mut iter, "--stage-command")?));
            }
            "--bootstrap-python" => {
                parsed.bootstrap_python =
                    Some(PathBuf::from(next_arg(&mut iter, "--bootstrap-python")?));
            }
            "--stage-timeout-s" => {
                let raw = next_arg(&mut iter, "--stage-timeout-s")?;
                let secs = raw
                    .parse::<u64>()
                    .map_err(|_| format!("invalid --stage-timeout-s: {raw:?}"))?;
                if secs == 0 {
                    return Err("--stage-timeout-s must be > 0".to_owned());
                }
                parsed.stage_timeout_s = secs;
            }
            "--help" | "-h" => {
                println!(
                    "meiva-host-root [--host-home PATH] [--user-home PATH] [--host ADDR] [--port PORT] [--agents-dir PATH] [--supervisor launchd|systemd|fake] [--stage-command PATH] [--bootstrap-python PATH] [--stage-timeout-s SECS] [--fake-delay-ms MS] [--max-archive-bytes BYTES] [--version]"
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

struct Backends {
    supervisor: Arc<dyn ServiceSupervisor>,
    prober: Arc<dyn HostProber>,
    stage_builder: Arc<dyn StageBuilder>,
    unit_renderer: Arc<dyn ReleaseUnitRenderer>,
    helper_converger: Arc<dyn PermissionsHelperConverger>,
}

fn build_backends(
    kind: SupervisorKind,
    config: &RootConfig,
    uid: u32,
    stage_builder: SubprocessStageBuilder,
) -> Backends {
    match kind {
        SupervisorKind::Launchd => Backends {
            supervisor: Arc::new(LaunchdSupervisor),
            prober: Arc::new(HttpHostProber),
            stage_builder: Arc::new(stage_builder),
            unit_renderer: Arc::new(SubprocessUnitRenderer::default()),
            helper_converger: Arc::new(LaunchdPermissionsHelperConverger::default()),
        },
        SupervisorKind::Systemd => Backends {
            supervisor: Arc::new(SystemdSupervisor),
            prober: Arc::new(HttpHostProber),
            stage_builder: Arc::new(stage_builder),
            unit_renderer: Arc::new(SubprocessUnitRenderer::default()),
            helper_converger: Arc::new(NoopPermissionsHelperConverger),
        },
        SupervisorKind::Fake => {
            let fake = Arc::new(FakeSupervisor::new(config.host_home.clone()));
            let cur_name = read_symlink_target(&config.host_home.join("current"))
                .and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()));
            let installed = find_installed(&config.agents_dir, &config.host_home, uid);
            for one in &installed.services {
                let ports = match one.kind.as_str() {
                    "host" => vec![config.local_port],
                    "web" => vec![one.web_port.unwrap_or(config.web_port)],
                    _ => Vec::new(),
                };
                let _ = fake.seed_running(&one.service.label, cur_name.as_deref(), ports);
            }
            for bridge in discover_bridges(&config.agents_dir).units {
                let _ = fake.seed_running(&bridge.label, None, Vec::new());
            }
            Backends {
                supervisor: fake,
                prober: Arc::new(FakeHostProber::new(config.host_home.clone())),
                stage_builder: Arc::new(FakeStageBuilder),
                unit_renderer: Arc::new(FakeUnitRenderer),
                helper_converger: Arc::new(NoopPermissionsHelperConverger),
            }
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
    let backends = build_backends(
        args.supervisor,
        &config,
        uid,
        SubprocessStageBuilder::new(
            args.stage_command,
            Duration::from_secs(args.stage_timeout_s),
        )
        .with_bootstrap_python(args.bootstrap_python),
    );
    let argv0 = env::args_os().next().map(|raw| {
        let p = PathBuf::from(raw);
        if p.is_absolute() {
            p
        } else {
            env::current_dir().map_or_else(|_| p.clone(), |cwd| cwd.join(&p))
        }
    });
    let root_sha = capture_root_sha(
        option_env!("MEIVA_ROOT_SHA"),
        argv0.as_deref(),
        &config.host_home,
    );
    let runtime = Arc::new(RootRuntime {
        config,
        supervisor: backends.supervisor,
        prober: backends.prober,
        clock: Arc::new(SystemClock::default()),
        stage_builder: backends.stage_builder,
        unit_renderer: backends.unit_renderer,
        helper_converger: backends.helper_converger,
        uid,
        root_pid: std::process::id(),
        root_sha,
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
    while !SHUTDOWN.load(Ordering::SeqCst) && !server.should_exit() {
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
