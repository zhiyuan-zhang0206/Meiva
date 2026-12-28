//! Pluggable process supervision backends (`launchd`, `systemd --user`, and in-memory `fake`).

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use crate::fs_ops::{resolve_path, write_bytes_atomic};
use crate::plist::launcher_prefix_length;
use crate::subprocess::{run_bounded, Ended};
use crate::wire::STOP_UNIT_GRACE_S;

const DEFAULT_POLL: Duration = Duration::from_millis(250);
const LAUNCHD_EXIT_TIMEOUT: Duration = Duration::from_secs((2.0 * STOP_UNIT_GRACE_S) as u64);
const LAUNCHCTL_NO_SUCH_SERVICE: i32 = 113;
const LAUNCHCTL_IN_PROGRESS: i32 = 36;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ServiceState {
    Running,
    Stopped,
    NotLoaded,
    Unknown,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct ServiceRef {
    pub label: String,
    pub uid: u32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProcessStatus {
    pub state: ServiceState,
    pub pid: Option<u32>,
}

impl ProcessStatus {
    pub fn running(pid: u32) -> Self {
        Self {
            state: ServiceState::Running,
            pid: Some(pid),
        }
    }

    pub fn stopped() -> Self {
        Self {
            state: ServiceState::Stopped,
            pid: None,
        }
    }

    pub fn not_loaded() -> Self {
        Self {
            state: ServiceState::NotLoaded,
            pid: None,
        }
    }

    pub fn unknown() -> Self {
        Self {
            state: ServiceState::Unknown,
            pid: None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct UnitSpec {
    pub service: ServiceRef,
    pub path: PathBuf,
    pub content: Vec<u8>,
    pub mode: u32,
}

/// Platform service-manager boundary implemented by launchd, systemd, and fake backends.
pub trait ServiceSupervisor: Send + Sync {
    fn start(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String>;
    fn stop(&self, service: &ServiceRef) -> Result<(), String>;
    fn reload(&self, unit: &UnitSpec) -> Result<Option<u32>, String>;
    fn status(&self, service: &ServiceRef) -> ProcessStatus;
    fn remove(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String>;
    fn process_release(&self, pid: u32, releases_dir: &Path) -> Option<String>;
    fn loopback_ports(&self, pid: u32) -> Vec<u16>;
}

/// Matches `DEPLOY_PREFLIGHT_TIMEOUT_S`, by which the Python root bounds the same commands.
const COMMAND_TIMEOUT: Duration = Duration::from_secs(60);
/// `systemctl` waits for the unit itself; systemd ends a stop and a start after 90 s each.
const SYSTEMD_JOB_TIMEOUT: Duration = Duration::from_secs(180);
const TIMED_OUT_CODE: i32 = 124;
/// Far above what any of these commands says about one service or process.
const MAX_COMMAND_OUTPUT_BYTES: usize = 1024 * 1024;

fn run_cmd(program: &str, args: &[&str]) -> Result<(i32, String), String> {
    run_cmd_within(program, args, COMMAND_TIMEOUT)
}

fn run_cmd_within(
    program: &str,
    args: &[&str],
    timeout: Duration,
) -> Result<(i32, String), String> {
    let run = run_bounded(
        Command::new(program).args(args),
        timeout,
        MAX_COMMAND_OUTPUT_BYTES,
    )?;
    let mut combined = String::from_utf8_lossy(&run.stdout).into_owned();
    combined.push_str(&String::from_utf8_lossy(&run.stderr));
    Ok(match run.ended {
        Ended::Exited(code) => (code, combined),
        Ended::Signaled(_) => (-1, combined),
        ended @ Ended::TimedOut(_) => (TIMED_OUT_CODE, format!("{combined}\n{program} {ended}")),
    })
}

/// Parse `pid = <N>` from `launchctl print` output unless state is `not running`.
pub fn parse_launchctl_pid(output: &str) -> Option<u32> {
    if is_launchctl_not_running(output) {
        return None;
    }
    for line in output.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("pid") {
            if let Some(rhs) = rest.trim_start().strip_prefix('=') {
                let digits = rhs.split_whitespace().next().unwrap_or_default();
                if let Ok(pid) = digits.parse::<u32>() {
                    if pid > 0 {
                        return Some(pid);
                    }
                }
            }
        }
    }
    None
}

fn launchd_uses_permissions_launcher(output: &str) -> bool {
    let mut lines = output.lines().map(str::trim);
    if lines.find(|line| *line == "arguments = {").is_none() {
        return false;
    }
    let args: Vec<&str> = lines.take_while(|line| *line != "}").take(3).collect();
    let program = output
        .lines()
        .find_map(|line| line.trim().strip_prefix("program = "));
    launcher_prefix_length(&args) != 0 && program.is_none_or(|path| path == args[0])
}

#[cfg(test)]
#[test]
fn launchd_wrapper_detection_checks_which_program_launchd_executes() {
    let helper = "/home/MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper";
    let args = format!("arguments = {{\n{helper}\n--run\n--\n/bin/true\n}}");
    assert!(launchd_uses_permissions_launcher(&format!(
        "program = {helper}\n{args}"
    )));
    assert!(!launchd_uses_permissions_launcher(&format!(
        "program = /bin/false\n{args}"
    )));
}

fn launchd_service_pid(output: &str) -> Option<u32> {
    let pid = parse_launchctl_pid(output)?;
    if !launchd_uses_permissions_launcher(output) {
        return Some(pid);
    }
    // Only the wrapper is managed by launchd. The direct child owns the
    // listeners and release cwd that the supervisor probes.
    let (code, children) = run_cmd("/usr/bin/pgrep", &["-P", &pid.to_string()]).ok()?;
    if code != 0 {
        return None;
    }
    children.trim().parse::<u32>().ok().filter(|pid| *pid > 0)
}

fn launchctl_states(output: &str) -> impl Iterator<Item = &str> {
    output.lines().filter_map(|line| {
        let rest = line.trim().strip_prefix("state")?;
        rest.trim_start().strip_prefix('=').map(str::trim)
    })
}

fn is_launchctl_not_running(output: &str) -> bool {
    launchctl_states(output).any(|rhs| rhs == "not running" || rhs.starts_with("not running "))
}

/// What `launchctl print` says of a loaded job. One that launchd holds back between two starts is
/// "spawn scheduled": it has no process.
fn launchd_job_status(output: &str) -> ProcessStatus {
    if is_launchctl_not_running(output) {
        return ProcessStatus::stopped();
    }
    if let Some(pid) = launchd_service_pid(output) {
        return ProcessStatus::running(pid);
    }
    let waits = parse_launchctl_pid(output).is_none()
        && launchctl_states(output)
            .next()
            .is_some_and(|state| !state.is_empty() && state != "running");
    if waits {
        ProcessStatus::stopped()
    } else {
        ProcessStatus::unknown()
    }
}

/// What `systemctl show` says of a unit. It prints the properties in an order of its own, whatever
/// order they were asked for in, so each is read by its name.
///
/// Stopped is only what surely has no process: an update stops such a Host without asking it.
fn systemd_unit_status(output: &str) -> ProcessStatus {
    // `None` when the property is missing or has two values.
    let property = |name: &str| {
        let mut values = output
            .lines()
            .filter_map(|line| line.trim().split_once('='))
            .filter(|(key, _)| *key == name)
            .map(|(_, value)| value);
        let first = values.next()?;
        values.all(|value| value == first).then_some(first)
    };
    let Some(load) = property("LoadState") else {
        return ProcessStatus::unknown();
    };
    let active = property("ActiveState");
    let pid = property("MainPID").and_then(|raw| raw.parse::<u32>().ok());
    match (load, active, pid) {
        // A unit whose file was deleted while it runs is not found either, and still has a process.
        ("not-found", Some("inactive"), Some(0)) => ProcessStatus::not_loaded(),
        (_, Some("active" | "reloading"), Some(pid)) if pid > 0 => ProcessStatus::running(pid),
        (_, Some("inactive" | "failed"), Some(0)) => ProcessStatus::stopped(),
        _ => ProcessStatus::unknown(),
    }
}

fn parse_loopback_ports_from_lsof(output: &str) -> Vec<u16> {
    let mut ports = Vec::new();
    for line in output.lines() {
        let trimmed = line.trim();
        let port_str = trimmed
            .strip_prefix("n127.0.0.1:")
            .or_else(|| trimmed.strip_prefix("n*:"));
        if let Some(raw) = port_str {
            if let Ok(port) = raw.parse::<u16>() {
                if !ports.contains(&port) {
                    ports.push(port);
                }
            }
        }
    }
    ports
}

fn extract_release_name(haystack: &str, releases_dir: &Path) -> Option<String> {
    let prefix = format!("{}/", resolve_path(releases_dir).display());
    let rest = haystack.split_once(&prefix)?.1;
    let name = rest
        .split(|ch: char| ch == '/' || ch.is_whitespace())
        .next()?;
    if name.is_empty() {
        None
    } else {
        Some(name.to_owned())
    }
}

/// Verify that macOS installation runs inside an Aqua GUI session rather than SSH Background.
pub fn check_aqua_gui_session(
    ssh_connection: Option<&str>,
    ssh_tty: Option<&str>,
    manager_name: &str,
    command_label: &str,
) -> Result<(), String> {
    if ssh_connection.is_some_and(|v| !v.trim().is_empty())
        || ssh_tty.is_some_and(|v| !v.trim().is_empty())
    {
        return Err(format!(
            "Refusing `{command_label}` from an SSH session: SSH runs in macOS Background domain, which breaks Aqua GUI session and TCC attribution."
        ));
    }
    if manager_name.trim() != "Aqua" {
        return Err(format!(
            "Refusing `{command_label}` outside the macOS Aqua GUI session (launchctl managername={manager_name:?})."
        ));
    }
    Ok(())
}

/// macOS `launchctl gui/<uid>/<label>` supervisor honoring the SSH-vs-GUI boundary.
#[derive(Debug, Default)]
pub struct LaunchdSupervisor;

impl LaunchdSupervisor {
    fn domain(service: &ServiceRef) -> String {
        format!("gui/{}", service.uid)
    }

    fn target(service: &ServiceRef) -> String {
        format!("gui/{}/{}", service.uid, service.label)
    }

    fn remains(&self, target: &str, pid: Option<u32>) -> bool {
        if let Some(p) = pid {
            let pid_str = p.to_string();
            if run_cmd("kill", &["-0", &pid_str]).is_ok_and(|(code, _)| code == 0) {
                return true;
            }
        }
        run_cmd("launchctl", &["print", target])
            .is_ok_and(|(code, _)| code != LAUNCHCTL_NO_SUCH_SERVICE)
    }

    fn unload(&self, service: &ServiceRef) -> Result<Option<u32>, String> {
        let target = Self::target(service);
        let (code, output) = run_cmd("launchctl", &["print", &target])?;
        if code == LAUNCHCTL_NO_SUCH_SERVICE {
            return Ok(None);
        }
        if code != 0 {
            return Err(format!(
                "launchctl print failed for {target}: {}",
                output.trim()
            ));
        }
        let pid = parse_launchctl_pid(&output);
        let (boot_code, boot_out) = run_cmd("launchctl", &["bootout", &target])?;
        let deadline = Instant::now() + LAUNCHD_EXIT_TIMEOUT;
        while self.remains(&target, pid) {
            if boot_code != 0 && boot_code != LAUNCHCTL_IN_PROGRESS {
                return Err(format!(
                    "launchctl bootout failed for {target}: {}",
                    boot_out.trim()
                ));
            }
            if Instant::now() >= deadline {
                return Err(format!(
                    "{target} (pid={pid:?}) still runs after bootout: {}",
                    boot_out.trim()
                ));
            }
            std::thread::sleep(DEFAULT_POLL);
        }
        Ok(pid)
    }
}

impl ServiceSupervisor for LaunchdSupervisor {
    fn start(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String> {
        let target = Self::target(service);
        let domain = Self::domain(service);
        let (code, output) = run_cmd("launchctl", &["print", &target])?;
        let (verb, step_args): (&str, Vec<String>) = if code != 0 {
            if let Some(path) = unit_path {
                (
                    "bootstrap",
                    vec!["bootstrap".to_owned(), domain, path.display().to_string()],
                )
            } else {
                ("kickstart", vec!["kickstart".to_owned(), target.clone()])
            }
        } else if parse_launchctl_pid(&output).is_none() {
            ("kickstart", vec!["kickstart".to_owned(), target.clone()])
        } else {
            return Ok(());
        };
        let refs: Vec<&str> = step_args.iter().map(String::as_str).collect();
        let (step_code, step_out) = run_cmd("launchctl", &refs)?;
        if step_code != 0 {
            return Err(format!(
                "launchctl {verb} failed for {target}: {}",
                step_out.trim()
            ));
        }
        Ok(())
    }

    fn stop(&self, service: &ServiceRef) -> Result<(), String> {
        let _ = self.unload(service)?;
        Ok(())
    }

    fn reload(&self, unit: &UnitSpec) -> Result<Option<u32>, String> {
        let domain = Self::domain(&unit.service);
        let target = Self::target(&unit.service);
        let old_pid = self.unload(&unit.service)?;
        write_bytes_atomic(&unit.path, &unit.content, unit.mode)
            .map_err(|err| format!("failed writing {}: {err}", unit.path.display()))?;
        let unit_str = unit.path.display().to_string();
        let mut last_output = String::new();
        let mut bootstrapped = false;
        for attempt in 0..10 {
            let (code, output) = run_cmd("launchctl", &["bootstrap", &domain, &unit_str])?;
            if code == 0 {
                bootstrapped = true;
                break;
            }
            last_output = output;
            if attempt < 9 {
                std::thread::sleep(Duration::from_secs(1));
            }
        }
        if !bootstrapped {
            return Err(format!(
                "launchctl bootstrap failed for {target}: {}",
                last_output.trim()
            ));
        }
        let _ = run_cmd("launchctl", &["kickstart", &target]);
        Ok(old_pid)
    }

    fn status(&self, service: &ServiceRef) -> ProcessStatus {
        let target = Self::target(service);
        let Ok((code, output)) = run_cmd("launchctl", &["print", &target]) else {
            return ProcessStatus::unknown();
        };
        if code == LAUNCHCTL_NO_SUCH_SERVICE {
            return ProcessStatus::not_loaded();
        }
        if code != 0 {
            return ProcessStatus::unknown();
        }
        launchd_job_status(&output)
    }

    fn remove(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String> {
        if let Some(path) = unit_path {
            let _ = fs::remove_file(path);
        }
        let target = Self::target(service);
        let _ = run_cmd("launchctl", &["bootout", &target]);
        Ok(())
    }

    fn process_release(&self, pid: u32, releases_dir: &Path) -> Option<String> {
        let pid_str = pid.to_string();
        let cmd = run_cmd("/bin/ps", &["-ww", "-o", "command=", "-p", &pid_str])
            .map(|(_, o)| o)
            .unwrap_or_default();
        let cwd = run_cmd(
            "/usr/sbin/lsof",
            &["-nP", "-a", "-p", &pid_str, "-d", "cwd", "-Fn"],
        )
        .map(|(_, o)| o)
        .unwrap_or_default();
        extract_release_name(&format!("{cmd}\n{cwd}"), releases_dir)
    }

    fn loopback_ports(&self, pid: u32) -> Vec<u16> {
        let pid_str = pid.to_string();
        let Ok((_, output)) = run_cmd(
            "/usr/sbin/lsof",
            &["-nP", "-a", "-p", &pid_str, "-iTCP", "-sTCP:LISTEN", "-Fn"],
        ) else {
            return Vec::new();
        };
        parse_loopback_ports_from_lsof(&output)
    }
}

/// Linux `systemctl --user` supervisor backend (fails loudly when `systemctl` is unavailable).
#[derive(Debug, Default)]
pub struct SystemdSupervisor;

impl SystemdSupervisor {
    fn unit_name(service: &ServiceRef) -> String {
        if service.label.ends_with(".service") {
            service.label.clone()
        } else {
            format!("{}.service", service.label)
        }
    }
}

impl ServiceSupervisor for SystemdSupervisor {
    fn start(&self, service: &ServiceRef, _unit_path: Option<&Path>) -> Result<(), String> {
        let unit = Self::unit_name(service);
        let (code, out) = run_cmd_within(
            "systemctl",
            &["--user", "start", &unit],
            SYSTEMD_JOB_TIMEOUT,
        )?;
        if code != 0 {
            return Err(format!(
                "systemctl --user start failed for {unit}: {}",
                out.trim()
            ));
        }
        Ok(())
    }

    fn stop(&self, service: &ServiceRef) -> Result<(), String> {
        let unit = Self::unit_name(service);
        let (code, out) =
            run_cmd_within("systemctl", &["--user", "stop", &unit], SYSTEMD_JOB_TIMEOUT)?;
        if code != 0 {
            return Err(format!(
                "systemctl --user stop failed for {unit}: {}",
                out.trim()
            ));
        }
        Ok(())
    }

    fn reload(&self, unit: &UnitSpec) -> Result<Option<u32>, String> {
        let old_pid = self.status(&unit.service).pid;
        write_bytes_atomic(&unit.path, &unit.content, unit.mode)
            .map_err(|err| format!("failed writing {}: {err}", unit.path.display()))?;
        let (dr_code, dr_out) = run_cmd("systemctl", &["--user", "daemon-reload"])?;
        if dr_code != 0 {
            return Err(format!(
                "systemctl --user daemon-reload failed: {}",
                dr_out.trim()
            ));
        }
        let unit_name = Self::unit_name(&unit.service);
        let (rs_code, rs_out) = run_cmd_within(
            "systemctl",
            &["--user", "restart", &unit_name],
            SYSTEMD_JOB_TIMEOUT,
        )?;
        if rs_code != 0 {
            return Err(format!(
                "systemctl --user restart failed for {unit_name}: {}",
                rs_out.trim()
            ));
        }
        Ok(old_pid)
    }

    fn status(&self, service: &ServiceRef) -> ProcessStatus {
        let unit = Self::unit_name(service);
        let Ok((code, out)) = run_cmd(
            "systemctl",
            &[
                "--user",
                "show",
                "-p",
                "LoadState",
                "-p",
                "ActiveState",
                "-p",
                "MainPID",
                &unit,
            ],
        ) else {
            return ProcessStatus::unknown();
        };
        if code != 0 {
            return ProcessStatus::unknown();
        }
        systemd_unit_status(&out)
    }

    fn remove(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String> {
        let unit = Self::unit_name(service);
        let _ = run_cmd_within(
            "systemctl",
            &["--user", "disable", "--now", &unit],
            SYSTEMD_JOB_TIMEOUT,
        );
        if let Some(path) = unit_path {
            let _ = fs::remove_file(path);
        }
        let _ = run_cmd("systemctl", &["--user", "daemon-reload"]);
        Ok(())
    }

    fn process_release(&self, pid: u32, releases_dir: &Path) -> Option<String> {
        let cmdline = fs::read_to_string(format!("/proc/{pid}/cmdline"))
            .unwrap_or_default()
            .replace('\0', " ");
        let cwd = fs::read_link(format!("/proc/{pid}/cwd"))
            .map(|p| p.display().to_string())
            .unwrap_or_default();
        extract_release_name(&format!("{cmdline}\n{cwd}"), releases_dir)
    }

    fn loopback_ports(&self, _pid: u32) -> Vec<u16> {
        Vec::new()
    }
}

#[derive(Debug, Clone)]
pub struct FakeServiceEntry {
    pub state: ServiceState,
    pub pid: Option<u32>,
    pub release: Option<String>,
    pub ports: Vec<u16>,
    pub unit_path: Option<PathBuf>,
}

#[derive(Debug)]
struct FakeSupervisorState {
    next_pid: u32,
    host_home: PathBuf,
    services: BTreeMap<String, FakeServiceEntry>,
    calls: Vec<String>,
    fail_on: Option<String>,
}

/// Deterministic in-memory supervisor used only under explicit `--supervisor fake` or unit tests.
pub struct FakeSupervisor {
    state: Mutex<FakeSupervisorState>,
}

impl FakeSupervisor {
    pub fn new(host_home: PathBuf) -> Self {
        Self {
            state: Mutex::new(FakeSupervisorState {
                next_pid: 4100,
                host_home,
                services: BTreeMap::new(),
                calls: Vec::new(),
                fail_on: None,
            }),
        }
    }

    pub fn seed_running(&self, label: &str, release: Option<&str>, ports: Vec<u16>) -> u32 {
        let mut guard = self.state.lock().expect("fake supervisor lock");
        let pid = guard.next_pid;
        guard.next_pid += 1;
        guard.services.insert(
            label.to_owned(),
            FakeServiceEntry {
                state: ServiceState::Running,
                pid: Some(pid),
                release: release.map(str::to_owned),
                ports,
                unit_path: None,
            },
        );
        pid
    }

    pub fn set_fail_on(&self, label: Option<&str>) {
        let mut guard = self.state.lock().expect("fake supervisor lock");
        guard.fail_on = label.map(str::to_owned);
    }

    pub fn calls(&self) -> Vec<String> {
        self.state
            .lock()
            .expect("fake supervisor lock")
            .calls
            .clone()
    }

    fn current_release_name(host_home: &Path) -> Option<String> {
        crate::fs_ops::read_symlink_target(&host_home.join("current"))
            .and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()))
    }
}

impl ServiceSupervisor for FakeSupervisor {
    fn start(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String> {
        let mut guard = self.state.lock().expect("fake supervisor lock");
        guard.calls.push(format!("start:{}", service.label));
        if guard.fail_on.as_deref() == Some(&service.label) {
            return Err(format!("injected start failure for {}", service.label));
        }
        let release = Self::current_release_name(&guard.host_home);
        let next_pid = guard.next_pid;
        let started_new = {
            let entry = guard
                .services
                .entry(service.label.clone())
                .or_insert_with(|| FakeServiceEntry {
                    state: ServiceState::Stopped,
                    pid: None,
                    release: None,
                    ports: Vec::new(),
                    unit_path: unit_path.map(Path::to_path_buf),
                });
            let bumped = if entry.state != ServiceState::Running {
                entry.state = ServiceState::Running;
                entry.pid = Some(next_pid);
                entry.release = release;
                true
            } else {
                false
            };
            if let Some(p) = unit_path {
                entry.unit_path = Some(p.to_path_buf());
            }
            bumped
        };
        if started_new {
            guard.next_pid += 1;
        }
        Ok(())
    }

    fn stop(&self, service: &ServiceRef) -> Result<(), String> {
        let mut guard = self.state.lock().expect("fake supervisor lock");
        guard.calls.push(format!("stop:{}", service.label));
        if let Some(entry) = guard.services.get_mut(&service.label) {
            entry.state = ServiceState::Stopped;
            entry.pid = None;
        }
        Ok(())
    }

    fn reload(&self, unit: &UnitSpec) -> Result<Option<u32>, String> {
        let mut guard = self.state.lock().expect("fake supervisor lock");
        guard.calls.push(format!("reload:{}", unit.service.label));
        if guard.fail_on.as_deref() == Some(&unit.service.label) {
            return Err(format!(
                "injected reload failure for {}",
                unit.service.label
            ));
        }
        write_bytes_atomic(&unit.path, &unit.content, unit.mode)
            .map_err(|err| format!("failed writing {}: {err}", unit.path.display()))?;
        let old_pid = guard.services.get(&unit.service.label).and_then(|e| e.pid);
        let release = Self::current_release_name(&guard.host_home);
        let new_pid = guard.next_pid;
        guard.next_pid += 1;
        let ports = guard
            .services
            .get(&unit.service.label)
            .map(|e| e.ports.clone())
            .unwrap_or_default();
        guard.services.insert(
            unit.service.label.clone(),
            FakeServiceEntry {
                state: ServiceState::Running,
                pid: Some(new_pid),
                release,
                ports,
                unit_path: Some(unit.path.clone()),
            },
        );
        Ok(old_pid)
    }

    fn status(&self, service: &ServiceRef) -> ProcessStatus {
        let guard = self.state.lock().expect("fake supervisor lock");
        match guard.services.get(&service.label) {
            Some(entry) if entry.state == ServiceState::Running => entry
                .pid
                .map_or_else(ProcessStatus::unknown, ProcessStatus::running),
            Some(_) => ProcessStatus::stopped(),
            None => ProcessStatus::not_loaded(),
        }
    }

    fn remove(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String> {
        let mut guard = self.state.lock().expect("fake supervisor lock");
        guard.calls.push(format!("remove:{}", service.label));
        if let Some(path) = unit_path {
            let _ = fs::remove_file(path);
        }
        let _ = guard.services.remove(&service.label);
        Ok(())
    }

    fn process_release(&self, pid: u32, _releases_dir: &Path) -> Option<String> {
        let guard = self.state.lock().expect("fake supervisor lock");
        guard
            .services
            .values()
            .find(|e| e.pid == Some(pid))
            .and_then(|e| e.release.clone())
    }

    fn loopback_ports(&self, pid: u32) -> Vec<u16> {
        let guard = self.state.lock().expect("fake supervisor lock");
        guard
            .services
            .values()
            .find(|e| e.pid == Some(pid))
            .map(|e| e.ports.clone())
            .unwrap_or_default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_launchctl_and_lsof_outputs() {
        let running = "gui/501/meiva.host.demo = {\n  state = running\n  pid = 4242\n}\n";
        assert_eq!(parse_launchctl_pid(running), Some(4242));
        let stopped = "gui/501/meiva.host.demo = {\n  state = not running\n  pid = 4242\n}\n";
        assert_eq!(parse_launchctl_pid(stopped), None);
        assert!(is_launchctl_not_running(stopped));
        // The dump also prints the environment and arguments of the service, whatever they are.
        let named_state =
            "gui/501/meiva.host.demo = {\n  environment = {\n    state_dir => /srv\n  }\n  state = running\n  pid = 4242\n}\n";
        assert_eq!(parse_launchctl_pid(named_state), Some(4242));

        let lsof = "p4242\nn127.0.0.1:18281\nn*:8290\nn127.0.0.1:18281\n";
        assert_eq!(parse_loopback_ports_from_lsof(lsof), vec![18281, 8290]);
    }

    #[test]
    fn a_job_that_launchd_holds_back_is_stopped_and_an_unclear_answer_is_unknown() {
        for (output, expected) in [
            (
                "\tstate = running\n\tpid = 4242\n",
                ProcessStatus::running(4242),
            ),
            ("\tstate = not running\n", ProcessStatus::stopped()),
            ("\tstate = spawn scheduled\n", ProcessStatus::stopped()),
            ("\tstate = running\n", ProcessStatus::unknown()),
            ("\tpath = /srv/job.plist\n", ProcessStatus::unknown()),
        ] {
            assert_eq!(launchd_job_status(output), expected, "{output}");
        }
    }

    #[test]
    fn a_systemd_unit_is_read_by_the_names_of_its_properties() {
        for (output, expected) in [
            (
                "MainPID=4242\nLoadState=loaded\nActiveState=active\n",
                ProcessStatus::running(4242),
            ),
            (
                "LoadState=loaded\nActiveState=active\nMainPID=4242\n",
                ProcessStatus::running(4242),
            ),
            (
                "MainPID=4242\nLoadState=loaded\nActiveState=reloading\n",
                ProcessStatus::running(4242),
            ),
            (
                "MainPID=7\nMainPID=7\nLoadState=loaded\nActiveState=active\n",
                ProcessStatus::running(7),
            ),
            (
                "MainPID=0\nLoadState=loaded\nActiveState=failed\n",
                ProcessStatus::stopped(),
            ),
            (
                "MainPID=0\nLoadState=loaded\nActiveState=inactive\n",
                ProcessStatus::stopped(),
            ),
            (
                "MainPID=0\nLoadState=not-found\nActiveState=inactive\n",
                ProcessStatus::not_loaded(),
            ),
            (
                "MainPID=4242\nLoadState=not-found\nActiveState=active\n",
                ProcessStatus::running(4242),
            ),
            (
                "MainPID=4242\nLoadState=not-found\nActiveState=reloading\n",
                ProcessStatus::running(4242),
            ),
            ("", ProcessStatus::unknown()),
        ] {
            assert_eq!(systemd_unit_status(output), expected, "{output}");
        }
        for unclear in [
            "MainPID=0\nLoadState=loaded\nActiveState=active\n",
            "MainPID=0\nLoadState=loaded\nActiveState=reloading\n",
            "MainPID=x\nLoadState=loaded\nActiveState=active\n",
            "MainPID=-1\nLoadState=loaded\nActiveState=inactive\n",
            "LoadState=loaded\nActiveState=active\n",
            "LoadState=loaded\nActiveState=inactive\n",
            "MainPID=4242\nLoadState=loaded\nActiveState=failed\n",
            "MainPID=4242\nLoadState=loaded\nActiveState=activating\n",
            "MainPID=4242\nLoadState=loaded\nActiveState=deactivating\n",
            "MainPID=0\nLoadState=loaded\nActiveState=\n",
            "MainPID=0\nLoadState=loaded\n",
            "MainPID=0\nActiveState=inactive\n",
            "MainPID=0\nMainPID=7\nLoadState=loaded\nActiveState=inactive\n",
            "MainPID=0\nLoadState=loaded\nActiveState=inactive\nActiveState=active\n",
            "MainPID=0\nLoadState=not-found\nLoadState=loaded\nActiveState=inactive\n",
            "LoadState=not-found\nActiveState=active\n",
            "LoadState=not-found\nActiveState=inactive\n",
            "MainPID=0\nLoadState=not-found\nActiveState=active\n",
            "MainPID=0\nMainPID=4242\nLoadState=not-found\nActiveState=active\n",
            "MainPID=0\nMainPID=4242\nLoadState=not-found\nActiveState=inactive\n",
        ] {
            assert_eq!(
                systemd_unit_status(unclear),
                ProcessStatus::unknown(),
                "{unclear}"
            );
        }
    }

    #[test]
    fn a_command_that_hangs_ends_with_the_timeout_code() {
        let started = Instant::now();
        let (code, output) = run_cmd_within(
            "/bin/sh",
            &["-c", "echo asked; sleep 30"],
            Duration::from_millis(200),
        )
        .expect("sh runs");
        assert_eq!(code, TIMED_OUT_CODE);
        assert_eq!(output, "asked\n\n/bin/sh timed out after 0.2s");
        assert!(started.elapsed() < Duration::from_secs(10));
    }

    #[test]
    fn enforces_aqua_gui_session_boundary() {
        assert!(check_aqua_gui_session(None, None, "Aqua", "meiva root install").is_ok());
        assert!(check_aqua_gui_session(Some("10.0.0.1 1 2"), None, "Aqua", "install").is_err());
        assert!(check_aqua_gui_session(None, Some("/dev/ttys001"), "Aqua", "install").is_err());
        assert!(check_aqua_gui_session(None, None, "Background", "install").is_err());
    }
}
