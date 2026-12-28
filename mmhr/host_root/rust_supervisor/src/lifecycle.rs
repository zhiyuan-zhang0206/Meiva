//! Core `/root/v1/*` lifecycle operations (`status`, `stop`, `start`, `stage`) and shared ports.

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime};

use serde_json::{Map, Value};

use crate::archive::extract_release_archive;
use crate::beside::BesideCore;
use crate::config::{read_bearer_token, read_release_record, reload_root_config, RootConfig};
use crate::fs_ops::{
    atomic_symlink, disk_free_bytes, elapsed_seconds, read_symlink_target, resolve_path, HostLayout,
};
use crate::host_units::{
    default_unit_mode, prepare_release, remove_replaced, PermissionsHelperConverger,
    PreparedRelease, ReleaseUnitRenderer,
};
use crate::http_client::{loopback_get, loopback_post_json};
use crate::metrics::{
    read_last_stop, record_stage_timings, record_start_metrics, record_stop_metrics, DrainOutcome,
};
use crate::plist::{
    discover_bridges, find_installed, unit_plist_eq, BridgeUnit, InstalledServices,
};
use crate::stage_builder::StageBuilder;
use crate::supervisor::{ServiceRef, ServiceState, ServiceSupervisor};
use crate::wire::{
    validate_git_sha, validate_release_id, HostHealth, HostQuiesceReply, HostQuiesceRequest,
    RootAction, RootLifecycleReply, RootLifecycleRequest, RootServiceState, RootStageReply,
    RootStatusReply, HOST_NAME, HOST_QUIESCE_PATH,
};

const POLL_INTERVAL: Duration = Duration::from_millis(250);
const PROBE_TIMEOUT: Duration = Duration::from_secs(2);
const LAUNCH_TIMEOUT_S: f64 = 5.0;

/// Clock and sleep boundary for deterministic testing.
pub trait Clock: Send + Sync {
    fn now_utc(&self) -> SystemTime;
    fn monotonic_s(&self) -> f64;
    fn sleep(&self, duration: Duration);
}

pub struct SystemClock {
    origin: Instant,
}

impl Default for SystemClock {
    fn default() -> Self {
        Self {
            origin: Instant::now(),
        }
    }
}

impl Clock for SystemClock {
    fn now_utc(&self) -> SystemTime {
        SystemTime::now()
    }

    fn monotonic_s(&self) -> f64 {
        self.origin.elapsed().as_secs_f64()
    }

    fn sleep(&self, duration: Duration) {
        std::thread::sleep(duration);
    }
}

/// Loopback HTTP probes to the managed Host and Web services.
pub trait HostProber: Send + Sync {
    fn probe_health(&self, port: u16, timeout: Duration) -> Option<HostHealth>;
    fn probe_url(&self, port: u16, path: &str, timeout: Duration) -> bool;
    fn post_quiesce(
        &self,
        port: u16,
        req: &HostQuiesceRequest,
        bearer_token: &str,
        timeout: Duration,
    ) -> Result<(u16, Vec<u8>), String>;
}

#[derive(Debug, Default)]
pub struct HttpHostProber;

impl HostProber for HttpHostProber {
    fn probe_health(&self, port: u16, timeout: Duration) -> Option<HostHealth> {
        let resp = loopback_get(port, "/healthz", timeout).ok()?;
        if !(200..300).contains(&resp.status) {
            return None;
        }
        serde_json::from_slice::<HostHealth>(&resp.body).ok()
    }

    fn probe_url(&self, port: u16, path: &str, timeout: Duration) -> bool {
        loopback_get(port, path, timeout).is_ok_and(|resp| resp.status == 200)
    }

    fn post_quiesce(
        &self,
        port: u16,
        req: &HostQuiesceRequest,
        bearer_token: &str,
        timeout: Duration,
    ) -> Result<(u16, Vec<u8>), String> {
        let body = serde_json::to_vec(req).map_err(|err| err.to_string())?;
        let resp = loopback_post_json(port, HOST_QUIESCE_PATH, &body, Some(bearer_token), timeout)
            .map_err(|err| err.to_string())?;
        Ok((resp.status, resp.body))
    }
}

/// Deterministic prober for `--supervisor fake` and isolated tests.
pub struct FakeHostProber {
    host_home: PathBuf,
}

impl FakeHostProber {
    pub fn new(host_home: PathBuf) -> Self {
        Self { host_home }
    }

    fn active_commit(&self) -> Option<String> {
        let cur = read_symlink_target(&self.host_home.join("current"))?;
        read_release_record(&cur).ok().flatten().map(|r| r.commit)
    }
}

impl HostProber for FakeHostProber {
    fn probe_health(&self, _port: u16, _timeout: Duration) -> Option<HostHealth> {
        Some(HostHealth {
            name: HOST_NAME.to_owned(),
            home: self.host_home.display().to_string(),
            sha: self.active_commit(),
            side_services: Vec::new(),
            unstarted_agents: Vec::new(),
            no_agent_database_opens: false,
            quiescing: false,
        })
    }

    fn probe_url(&self, _port: u16, _path: &str, _timeout: Duration) -> bool {
        true
    }

    fn post_quiesce(
        &self,
        _port: u16,
        _req: &HostQuiesceRequest,
        _bearer_token: &str,
        _timeout: Duration,
    ) -> Result<(u16, Vec<u8>), String> {
        let reply = HostQuiesceReply {
            ok: true,
            quiescing: true,
            drained: true,
            running_turns: 0,
            ready_at: None,
            quiesce_started_at: None,
        };
        serde_json::to_vec(&reply)
            .map(|body| (200, body))
            .map_err(|err| err.to_string())
    }
}

/// Shared runtime collaborators injected into the HTTP server and lifecycle handlers.
pub struct RootRuntime {
    pub config: RootConfig,
    pub supervisor: Arc<dyn ServiceSupervisor>,
    pub prober: Arc<dyn HostProber>,
    pub clock: Arc<dyn Clock>,
    pub stage_builder: Arc<dyn StageBuilder>,
    pub unit_renderer: Arc<dyn ReleaseUnitRenderer>,
    pub helper_converger: Arc<dyn PermissionsHelperConverger>,
    pub uid: u32,
    pub root_pid: u32,
    pub root_sha: Option<String>,
    pub op_delay: Duration,
}

#[derive(Debug)]
pub enum StageError {
    BadRequest(String),
    Internal(String),
}

pub(crate) fn link_name(link: &Path) -> Option<String> {
    read_symlink_target(link).and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()))
}

fn service_state(rt: &RootRuntime, name: &str, service: &ServiceRef) -> RootServiceState {
    let st = rt.supervisor.status(service);
    RootServiceState {
        name: name.to_owned(),
        label: service.label.clone(),
        running: st.state == ServiceState::Running,
        pid: st.pid,
    }
}

pub(crate) fn answering_host(rt: &RootRuntime, service: &ServiceRef) -> Option<(u16, HostHealth)> {
    let pid = rt.supervisor.status(service).pid?;
    for port in rt.supervisor.loopback_ports(pid) {
        if let Some(health) = rt.prober.probe_health(port, PROBE_TIMEOUT) {
            if health.name == HOST_NAME
                && resolve_path(Path::new(&health.home)) == resolve_path(&rt.config.host_home)
            {
                return Some((port, health));
            }
        }
    }
    None
}

pub(crate) fn web_serves_release(
    rt: &RootRuntime,
    service: &ServiceRef,
    port: u16,
    release: &Path,
) -> bool {
    let Some(pid) = rt.supervisor.status(service).pid else {
        return false;
    };
    let expected_name = release.file_name().and_then(|n| n.to_str());
    let release_parent = release.parent().unwrap_or(release);
    rt.supervisor
        .process_release(pid, release_parent)
        .as_deref()
        == expected_name
        && rt.supervisor.loopback_ports(pid).contains(&port)
        && rt.prober.probe_url(port, "/login", PROBE_TIMEOUT)
}

fn release_commit(release: &Path) -> Result<String, String> {
    let record = read_release_record(release)?
        .ok_or_else(|| format!("{} does not say of which commit it is", release.display()))?;
    Ok(record.commit)
}

pub(crate) fn wait_until<F>(clock: &dyn Clock, timeout_s: f64, mut predicate: F) -> bool
where
    F: FnMut() -> bool,
{
    let deadline = clock.monotonic_s() + timeout_s.max(0.0);
    while !predicate() {
        if clock.monotonic_s() >= deadline {
            return false;
        }
        clock.sleep(POLL_INTERVAL);
    }
    true
}

pub(crate) fn maybe_delay(rt: &RootRuntime) {
    if !rt.op_delay.is_zero() {
        rt.clock.sleep(rt.op_delay);
    }
}

pub fn get_status(rt: &RootRuntime) -> RootStatusReply {
    let layout = HostLayout::new(rt.config.host_home.clone());
    let release = read_symlink_target(&layout.current_link());
    let installed = find_installed(&rt.config.agents_dir, &rt.config.host_home, rt.uid);
    let services: Vec<RootServiceState> = installed
        .services
        .iter()
        .map(|one| service_state(rt, &one.kind, &one.service))
        .collect();
    let found_bridges = discover_bridges(&rt.config.agents_dir);
    let bridges: Vec<RootServiceState> = found_bridges
        .units
        .iter()
        .map(|unit| {
            service_state(
                rt,
                &unit.label,
                &ServiceRef {
                    label: unit.label.clone(),
                    uid: rt.uid,
                },
            )
        })
        .collect();

    let mut degraded: Vec<String> = services
        .iter()
        .chain(bridges.iter())
        .filter(|s| !s.running && s.name != "host" && s.name != "web")
        .map(|s| format!("{}: it is not running", s.name))
        .collect();

    if let Some(rel) = release.as_deref() {
        let rel_name = rel.file_name().and_then(|n| n.to_str());
        let parent = rel.parent().unwrap_or(rel);
        for one in &installed.services {
            if one.kind == "host" {
                continue;
            }
            if let Some(pid) = rt.supervisor.status(&one.service).pid {
                if let Some(runs) = rt.supervisor.process_release(pid, parent) {
                    if rel_name.is_some() && Some(runs.as_str()) != rel_name {
                        degraded.push(format!(
                            "{}: it runs {runs}, not {}",
                            one.kind,
                            rel_name.unwrap_or("")
                        ));
                    }
                }
            }
        }
    }
    degraded.extend(found_bridges.unreadable);

    let (host_healthy, host_said) = evaluate_host_state(rt, &installed, release.as_deref());
    degraded.extend(host_said);

    let web_healthy = release.as_deref().is_some_and(|rel| {
        installed
            .services
            .iter()
            .filter(|one| one.kind == "web")
            .any(|one| {
                let port = one.web_port.unwrap_or(rt.config.web_port);
                web_serves_release(rt, &one.service, port, rel)
            })
    });

    RootStatusReply {
        node: rt.config.node.clone(),
        root_pid: rt.root_pid,
        root_sha: rt.root_sha.clone(),
        current_release: link_name(&layout.current_link()),
        previous_release: link_name(&layout.previous_link()),
        host_healthy,
        web_healthy,
        services,
        bridges,
        degraded,
    }
}

fn evaluate_host_state(
    rt: &RootRuntime,
    installed: &InstalledServices,
    release: Option<&Path>,
) -> (bool, Vec<String>) {
    let mut found = None;
    for one in installed.hosts() {
        if let Some((_, health)) = answering_host(rt, &one.service) {
            found = Some(health);
            break;
        }
    }
    let Some(health) = found else {
        return (false, Vec::new());
    };
    let mut said = health.services_down();
    said.extend(health.agents_left_out());
    let Some(rel) = release else {
        return (false, said);
    };
    let expected = match release_commit(rel) {
        Ok(c) => c,
        Err(err) => {
            said.insert(0, format!("host: {err}"));
            return (false, said);
        }
    };
    if health.sha.as_deref() != Some(expected.as_str()) {
        said.insert(
            0,
            format!(
                "host: the Host serves commit {:?}, not {expected}",
                health.sha
            ),
        );
        return (false, said);
    }
    if health.quiescing {
        said.insert(
            0,
            "host: the Host starts no new turns: it was asked to stop".to_owned(),
        );
        return (false, said);
    }
    (true, said)
}

pub(crate) fn drain_host_if_running(
    rt: &RootRuntime,
    service: &ServiceRef,
    timeout_s: f64,
) -> Result<DrainOutcome, String> {
    match rt.supervisor.status(service).state {
        ServiceState::Running => {}
        ServiceState::Unknown => {
            return Ok(DrainOutcome {
                degraded: vec![
                    "host: it was stopped without waiting for its turns, because its state is unknown"
                        .to_owned(),
                ],
                ..DrainOutcome::default()
            });
        }
        ServiceState::Stopped | ServiceState::NotLoaded => return Ok(DrainOutcome::default()),
    }
    let unasked =
        "host: it was stopped without waiting for its turns, because it did not answer".to_owned();
    let started_at = rt.clock.now_utc();
    let t_quiesce = rt.clock.monotonic_s();
    let Some((port, _)) = answering_host(rt, service) else {
        return Ok(DrainOutcome {
            degraded: vec![unasked],
            ..DrainOutcome::default()
        });
    };
    let token = read_bearer_token(&rt.config.host_home)
        .ok_or_else(|| "meiva.token unavailable for host quiesce".to_owned())?;
    let req = HostQuiesceRequest {
        timeout_s,
        status_only: false,
    };
    let timeout = Duration::from_secs_f64((timeout_s + 5.0).max(1.0));
    let (status, body) = match rt.prober.post_quiesce(port, &req, &token, timeout) {
        Ok(pair) => pair,
        Err(_) => {
            return Ok(DrainOutcome {
                degraded: vec![unasked],
                ..DrainOutcome::default()
            });
        }
    };
    if status != 200 {
        return Err(format!("host quiesce rejected (HTTP {status})"));
    }
    let reply: HostQuiesceReply = serde_json::from_slice(&body)
        .map_err(|_| "host quiesce reply does not match its contract".to_owned())?;
    if !reply.ok || !reply.quiescing {
        return Err("host did not enter quiesce".to_owned());
    }
    Ok(DrainOutcome {
        degraded: Vec::new(),
        quiesced: true,
        started_at: Some(started_at),
        elapsed_s: Some(elapsed_seconds(t_quiesce, rt.clock.monotonic_s())),
        drained: Some(reply.drained),
        remaining_turns: Some(reply.running_turns),
    })
}

fn stop_order(installed: &InstalledServices, bridges: &[BridgeUnit], uid: u32) -> Vec<ServiceRef> {
    let mut order: Vec<ServiceRef> = bridges
        .iter()
        .map(|b| ServiceRef {
            label: b.label.clone(),
            uid,
        })
        .collect();
    order.extend(
        installed
            .services
            .iter()
            .filter(|s| s.kind != "host")
            .map(|s| s.service.clone()),
    );
    order.extend(installed.hosts().map(|s| s.service.clone()));
    order
}

pub fn stop_services(rt: &RootRuntime, req: &RootLifecycleRequest) -> RootLifecycleReply {
    maybe_delay(rt);
    let mut stopped = Vec::new();
    let mut degraded = Vec::new();
    let mut drain_outcomes = Vec::new();
    let t_stop_start = rt.clock.monotonic_s();
    let layout = HostLayout::new(rt.config.host_home.clone());

    let result: Result<(), String> = (|| {
        let installed = find_installed(&rt.config.agents_dir, &rt.config.host_home, rt.uid);
        let bridges = if req.include_bridges {
            discover_bridges(&rt.config.agents_dir)
        } else {
            Default::default()
        };
        // A stop that leaves the turns no time asks no Host. An update always asks, unless forced.
        let asked = installed.hosts().filter(|_| req.drain_timeout_s > 0.0);
        for host_svc in asked {
            let outcome = drain_host_if_running(rt, &host_svc.service, req.drain_timeout_s)?;
            degraded.extend(outcome.degraded.clone());
            drain_outcomes.push(outcome);
        }
        for service in stop_order(&installed, &bridges.units, rt.uid) {
            rt.supervisor.stop(&service)?;
            stopped.push(service.label);
        }
        degraded.extend(bridges.unreadable);
        for unknown in &installed.unreadable {
            if rt.supervisor.status(unknown).state == ServiceState::Running {
                degraded.push(format!(
                    "{}: it runs, and its definition does not say whether it is of this Host",
                    unknown.label
                ));
            }
        }
        Ok(())
    })();

    if let Err(err) = result {
        return RootLifecycleReply {
            node: rt.config.node.clone(),
            ok: false,
            action: RootAction::Stop,
            stopped_or_started: stopped,
            degraded: Vec::new(),
            error: Some(err),
        };
    }

    let stop_total_s = elapsed_seconds(t_stop_start, rt.clock.monotonic_s());
    record_stop_metrics(
        &layout,
        &drain_outcomes,
        rt.clock.now_utc(),
        stop_total_s,
        link_name(&layout.current_link()),
    );
    RootLifecycleReply {
        node: rt.config.node.clone(),
        ok: true,
        action: RootAction::Stop,
        stopped_or_started: stopped,
        degraded,
        error: None,
    }
}

pub(crate) fn require_release_serving(
    rt: &RootRuntime,
    service: &ServiceRef,
    expected_sha: &str,
) -> Result<HostHealth, String> {
    let (_, health) = answering_host(rt, service)
        .ok_or_else(|| "the Host stopped serving after it had started".to_owned())?;
    if health.sha.as_deref() != Some(expected_sha) {
        return Err(format!(
            "the Host serves commit {:?}, not {expected_sha}",
            health.sha
        ));
    }
    if health.quiescing {
        return Err("the Host starts no new turns: it was asked to stop".to_owned());
    }
    Ok(health)
}

/// The Meiva Harness of a release, which is the one its Host runs; `None` for a Host without one.
///
/// An error when it is not installed: the Host would go on with the harness of another release.
pub(crate) fn harness_release(
    config: &RootConfig,
    commit_sha: &str,
) -> Result<Option<PathBuf>, String> {
    if config.meiva_harness_executable.is_none() {
        return Ok(None);
    }
    let candidate = config.meiva_home.join("harness/releases").join(commit_sha);
    if !candidate.is_dir() {
        return Err(format!(
            "the Meiva Harness of commit {commit_sha} is not installed at {}; update to a release \
             staged since host.json has meiva_harness_executable, or remove that setting",
            candidate.display()
        ));
    }
    Ok(Some(candidate))
}

pub(crate) fn switch_harness(config: &RootConfig, release: &Path) -> Result<(), String> {
    atomic_symlink(&config.meiva_home.join("harness/current"), release)
        .map_err(|err| format!("failed switching harness current symlink: {err}"))
}

fn running_release(
    rt: &RootRuntime,
    service: &ServiceRef,
    releases_dir: &Path,
) -> (Option<u32>, Option<String>) {
    let mut pid = None;
    let mut release = None;
    let _ = wait_until(rt.clock.as_ref(), LAUNCH_TIMEOUT_S, || {
        pid = rt.supervisor.status(service).pid;
        release = pid.and_then(|p| rt.supervisor.process_release(p, releases_dir));
        pid.is_none() || release.is_some()
    });
    (pid, release)
}

fn require_nothing_at_odds(
    rt: &RootRuntime,
    prepared: &PreparedRelease,
    release: &Path,
    release_name: &str,
) -> Result<(), String> {
    let unit_mode = default_unit_mode();
    let releases_dir = release.parent().unwrap_or(release);
    let mut found = Vec::new();
    for one in &prepared.installed.services {
        if prepared.units.problems.contains_key(&one.kind) {
            continue;
        }
        let (pid, runs) = running_release(rt, &one.service, releases_dir);
        if pid.is_none() {
            continue;
        }
        let unit = prepared
            .units
            .spec_for(&one.kind, &rt.config.agents_dir, rt.uid, unit_mode);
        let answering = if one.kind == "host" {
            answering_host(rt, &one.service)
        } else {
            None
        };
        let disk_bytes = fs::read(&one.path).ok();
        let settings_differ = match (&unit, &disk_bytes) {
            (Some(u), Some(disk)) => {
                u.service != one.service
                    || !unit_plist_eq(&u.content, disk)
                    || answering
                        .as_ref()
                        .is_some_and(|(port, _)| *port != prepared.config.local_port)
            }
            _ => true,
        };
        if settings_differ {
            found.push(format!(
                "{}: it runs with other settings than host.json has now",
                one.kind
            ));
        } else if runs.as_deref() != Some(release_name) {
            found.push(format!(
                "{}: it runs {}, not {release_name}",
                one.kind,
                runs.as_deref().unwrap_or("an unknown release")
            ));
        } else if answering.as_ref().is_some_and(|(_, h)| h.quiescing) {
            found.push(format!(
                "{}: it starts no new turns, because it was asked to stop",
                one.kind
            ));
        }
    }
    if !found.is_empty() {
        return Err(format!(
            "{}. Run `meiva stop`, then `meiva start`",
            found.join("; ")
        ));
    }
    Ok(())
}

/// Start everything beside the Host and wait for it; returns what does not work.
fn start_beside_and_bridges<'a>(
    rt: &RootRuntime,
    prepared: &PreparedRelease,
    release: &'a Path,
    req: &RootLifecycleRequest,
    mut beside: BesideCore<'a>,
    started: &mut Vec<String>,
    timings: &mut Map<String, Value>,
) -> Vec<String> {
    let t_beside = rt.clock.monotonic_s();
    if prepared.units.host_permissions_launcher().is_none() {
        let _ = beside.step(
            "permissions-helper",
            rt.helper_converger.converge(release, &prepared.config),
        );
    }
    let specs = prepared
        .units
        .specs(&rt.config.agents_dir, rt.uid, default_unit_mode());
    let (web, sidecars): (Vec<_>, Vec<_>) = specs
        .into_iter()
        .filter(|(kind, _)| kind != "host")
        .partition(|(kind, _)| kind == "web");
    for (kind, unit) in sidecars.into_iter().chain(web) {
        if rt.supervisor.status(&unit.service).state != ServiceState::Running
            && !beside.step(&kind, rt.supervisor.reload(&unit))
        {
            continue;
        }
        started.push(unit.service.label.clone());
        if kind == "web" {
            beside.expect_web(unit.service, prepared.config.web_port, release);
        } else {
            beside.expect_running(kind, unit.service);
        }
    }

    let found_bridges = if req.include_bridges {
        discover_bridges(&rt.config.agents_dir)
    } else {
        Default::default()
    };
    if !found_bridges.units.is_empty() {
        let t_bridges = rt.clock.monotonic_s();
        for bridge in found_bridges.units {
            let service = ServiceRef {
                label: bridge.label.clone(),
                uid: rt.uid,
            };
            let start = rt.supervisor.start(&service, Some(&bridge.plist_path));
            if beside.step(&bridge.label, start) {
                started.push(bridge.label.clone());
                beside.expect_running(bridge.label, service);
            }
        }
        timings.insert(
            "bridges_s".to_owned(),
            Value::from(elapsed_seconds(t_bridges, rt.clock.monotonic_s())),
        );
    }

    let mut degraded = prepared.units.problem_lines();
    degraded.extend(found_bridges.unreadable);
    degraded.extend(beside.settle(req.web_health_timeout_s));
    timings.insert(
        "start_beside_s".to_owned(),
        Value::from(elapsed_seconds(t_beside, rt.clock.monotonic_s())),
    );
    degraded
}

pub fn start_services(rt: &RootRuntime, req: &RootLifecycleRequest) -> RootLifecycleReply {
    maybe_delay(rt);
    let mut started = Vec::new();
    let mut degraded = Vec::new();
    let layout = HostLayout::new(rt.config.host_home.clone());
    let t_start = rt.clock.monotonic_s();
    let wall_started_at = rt.clock.now_utc();
    let last_stop = read_last_stop(&layout);
    let mut timings = Map::new();

    let outcome: Result<(String, SystemTime, SystemTime), String> = (|| {
        let release = read_symlink_target(&layout.current_link())
            .ok_or_else(|| "no release is active on this host; run `meiva update`".to_owned())?;
        let release_name = release
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .ok_or_else(|| "active release symlink has no name".to_owned())?;
        let commit_sha = release_commit(&release)?;
        let prepared = prepare_release(
            &release,
            &rt.config,
            rt.unit_renderer.as_ref(),
            rt.supervisor.as_ref(),
            rt.uid,
        )?;
        require_nothing_at_odds(rt, &prepared, &release, &release_name)?;
        let switched = harness_release(&prepared.config, &commit_sha)
            .and_then(|one| one.map_or(Ok(()), |one| switch_harness(&prepared.config, &one)));
        if let Err(err) = switched {
            degraded.push(format!("harness: {err}"));
        }
        prepared.units.install_launchers(&layout)?;
        let _ = remove_replaced(
            &prepared.installed,
            &prepared.units,
            rt.supervisor.as_ref(),
            &mut degraded,
        )?;
        let host_unit = prepared
            .units
            .spec_for("host", &rt.config.agents_dir, rt.uid, default_unit_mode())
            .ok_or_else(|| "no host service unit rendered".to_owned())?;

        if prepared.units.host_permissions_launcher().is_some() {
            rt.helper_converger
                .converge(&release, &prepared.config)
                .map_err(|err| format!("permissions-helper: {err}"))?;
        }
        let t_host = rt.clock.monotonic_s();
        if rt.supervisor.status(&host_unit.service).state != ServiceState::Running {
            let _ = rt.supervisor.reload(&host_unit)?;
        }
        let ok = wait_until(rt.clock.as_ref(), req.health_timeout_s, || {
            answering_host(rt, &host_unit.service).is_some()
        });
        if !ok {
            return Err("host health probe failed after start".to_owned());
        }
        let ans = answering_host(rt, &host_unit.service);
        prepared.require_used_by(ans.as_ref().map(|(p, h)| (*p, h)))?;
        let _ = require_release_serving(rt, &host_unit.service, &commit_sha)?;
        let wall_host_ready = rt.clock.now_utc();
        timings.insert(
            "start_host_s".to_owned(),
            Value::from(elapsed_seconds(t_host, rt.clock.monotonic_s())),
        );
        started.push(host_unit.service.label.clone());
        let mut beside = BesideCore::new(rt);
        beside.expect_host_services(&host_unit.service);
        degraded.extend(start_beside_and_bridges(
            rt,
            &prepared,
            &release,
            req,
            beside,
            &mut started,
            &mut timings,
        ));
        let wall_services_ready = rt.clock.now_utc();
        // The Host may have ended while the others started, and without its core nothing is.
        let serving = require_release_serving(rt, &host_unit.service, &commit_sha)?;
        degraded.extend(serving.agents_left_out());
        timings.insert(
            "total_s".to_owned(),
            Value::from(elapsed_seconds(t_start, rt.clock.monotonic_s())),
        );
        Ok((release_name, wall_host_ready, wall_services_ready))
    })();

    let (release_name, wall_host_ready, wall_services_ready) = match outcome {
        Ok(tuple) => tuple,
        Err(err) => {
            return RootLifecycleReply {
                node: rt.config.node.clone(),
                ok: false,
                action: RootAction::Start,
                stopped_or_started: started,
                degraded: Vec::new(),
                error: Some(err),
            };
        }
    };

    record_start_metrics(
        &layout,
        &release_name,
        last_stop.as_ref(),
        wall_started_at,
        wall_host_ready,
        wall_services_ready,
        &timings,
    );
    RootLifecycleReply {
        node: rt.config.node.clone(),
        ok: true,
        action: RootAction::Start,
        stopped_or_started: started,
        degraded,
        error: None,
    }
}

/// Require `min_free_mb` free, clearing what earlier stages left behind when there is less.
///
/// The caller holds the single-flight guard, so nothing but `archive_path` is in use there.
fn ensure_disk_headroom(
    layout: &HostLayout,
    min_free_mb: u64,
    archive_path: &Path,
) -> Result<(), String> {
    let staging_dir = layout.deploy_staging_dir();
    let required_bytes = min_free_mb.saturating_mul(1024 * 1024);
    let free_bytes =
        || disk_free_bytes(&staging_dir).map_err(|err| format!("disk space check failed: {err}"));
    if free_bytes()? >= required_bytes {
        return Ok(());
    }
    for entry in fs::read_dir(&staging_dir).into_iter().flatten().flatten() {
        if Some(entry.file_name().as_os_str()) == archive_path.file_name() {
            continue;
        }
        let path = entry.path();
        let _ = if entry.file_type().is_ok_and(|kind| kind.is_dir()) {
            fs::remove_dir_all(&path)
        } else {
            fs::remove_file(&path)
        };
    }
    let free = free_bytes()?;
    if free < required_bytes {
        return Err(format!(
            "Insufficient disk space: {free} bytes free, need {required_bytes}"
        ));
    }
    Ok(())
}

pub fn stage_release(
    rt: &RootRuntime,
    archive_path: &Path,
    release_id: &str,
    sha: &str,
    include_bridges: bool,
) -> Result<RootStageReply, StageError> {
    maybe_delay(rt);
    let valid_id = validate_release_id(release_id).map_err(StageError::BadRequest)?;
    let valid_sha = validate_git_sha(sha).map_err(StageError::BadRequest)?;
    let layout = HostLayout::new(rt.config.host_home.clone());
    let target_release = resolve_path(&layout.releases_dir().join(&valid_id));
    for link in [layout.current_link(), layout.previous_link()] {
        if let Some(selected) = read_symlink_target(&link) {
            if selected == target_release {
                return Err(StageError::BadRequest(format!(
                    "Cannot restage selected release: {valid_id}"
                )));
            }
        }
    }
    let config = reload_root_config(&rt.config).map_err(StageError::Internal)?;
    ensure_disk_headroom(&layout, config.min_free_mb, archive_path)
        .map_err(StageError::Internal)?;
    let extract_dir = layout
        .deploy_staging_dir()
        .join(format!("root-stage-{valid_id}"));
    let _ = fs::remove_dir_all(&extract_dir);
    fs::create_dir_all(&extract_dir)
        .map_err(|err| StageError::Internal(format!("failed creating extract dir: {err}")))?;

    let t_stage_start = rt.clock.monotonic_s();
    let result = (|| -> Result<Vec<String>, StageError> {
        let t_extract = rt.clock.monotonic_s();
        let source_root =
            extract_release_archive(archive_path, &extract_dir).map_err(StageError::BadRequest)?;
        let record = read_release_record(&source_root)
            .map_err(StageError::BadRequest)?
            .ok_or_else(|| {
                StageError::BadRequest("Release archive is missing .meiva-release.json".to_owned())
            })?;
        if record.commit != valid_sha {
            return Err(StageError::BadRequest(format!(
                "Release archive commit {} != {valid_sha}",
                record.commit
            )));
        }
        let extract_s = elapsed_seconds(t_extract, rt.clock.monotonic_s());
        let keep_staging: Vec<String> = [archive_path.file_name(), extract_dir.file_name()]
            .into_iter()
            .flatten()
            .map(|name| name.to_string_lossy().into_owned())
            .collect();
        let t_build = rt.clock.monotonic_s();
        let build_out = rt
            .stage_builder
            .build(
                &source_root,
                &valid_id,
                &valid_sha,
                include_bridges,
                &keep_staging,
                &config,
            )
            .map_err(StageError::Internal)?;
        let build_s = elapsed_seconds(t_build, rt.clock.monotonic_s());
        let total_s = elapsed_seconds(t_stage_start, rt.clock.monotonic_s());
        let mut stage_timings = Map::new();
        stage_timings.insert("extract_s".to_owned(), Value::from(extract_s));
        stage_timings.insert("build_s".to_owned(), Value::from(build_s));
        if let Some(prune_s) = build_out.prune_s {
            stage_timings.insert("prune_s".to_owned(), Value::from(prune_s));
        }
        stage_timings.insert("total_s".to_owned(), Value::from(total_s));
        let mut extra = Map::new();
        if let Some(prune) = &build_out.prune {
            extra.insert("prune_pending".to_owned(), Value::from(false));
            if let Ok(val) = serde_json::to_value(prune) {
                extra.insert("prune".to_owned(), val);
            }
        }
        let status_path = layout.deploy_runs_dir().join(format!("{valid_id}.json"));
        record_stage_timings(
            &status_path,
            &valid_id,
            &valid_sha,
            &stage_timings,
            rt.clock.now_utc(),
            &extra,
        );
        if let Some(prune) = &build_out.prune {
            let timings_json =
                serde_json::to_string(&Value::Object(stage_timings)).unwrap_or_default();
            eprintln!(
                "stage_release complete release_id={valid_id} sha={} stage_timings={timings_json} prune_status={}",
                &valid_sha[..10],
                prune.status
            );
        }
        Ok(build_out.staged_bridges)
    })();
    let _ = fs::remove_dir_all(&extract_dir);

    let staged_bridges = result?;
    Ok(RootStageReply {
        node: rt.config.node.clone(),
        ok: true,
        release_id: valid_id,
        sha: valid_sha,
        staged_bridges,
        error: None,
    })
}
