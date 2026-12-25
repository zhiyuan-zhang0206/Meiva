//! Core `/root/v1/*` lifecycle operations decoupled from OS/network/clock side effects.

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime};

use serde_json::{Map, Value};

use crate::archive::extract_release_archive;
use crate::config::{read_bearer_token, read_release_record, RootConfig};
use crate::fs_ops::{
    atomic_symlink, disk_free_bytes, elapsed_seconds, read_symlink_target, FileLock, HostLayout,
};
use crate::http_client::{loopback_get, loopback_post_json};
use crate::metrics::{
    base_status_extra, build_cross_step_downtime, clear_last_stop, read_last_stop,
    record_bridge_activation_metrics, record_stage_timings, record_start_metrics,
    record_stop_metrics, write_deploy_status, DeployStatusRecord, DrainOutcome,
};
use crate::plist::{
    bridge_release_python, discover_bridges, find_installed, retarget_bridge_plist, BridgeUnit,
    InstalledService, InstalledServices,
};
use crate::supervisor::{ServiceRef, ServiceState, ServiceSupervisor, UnitSpec};
use crate::wire::{
    validate_git_sha, validate_release_id, HostHealth, HostQuiesceReply, HostQuiesceRequest,
    RootAction, RootActivateReply, RootActivateRequest, RootHealthReply, RootLifecycleReply,
    RootLifecycleRequest, RootRollbackRequest, RootServiceState, RootStageReply, RootStatusReply,
    HOST_NAME, HOST_QUIESCE_PATH,
};

const POLL_INTERVAL: Duration = Duration::from_millis(250);
const PROBE_TIMEOUT: Duration = Duration::from_secs(2);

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

/// Stage builder responsible for turning an extracted source tree into a runnable release.
pub trait StageBuilder: Send + Sync {
    fn build(
        &self,
        source_root: &Path,
        release_id: &str,
        sha: &str,
        include_bridges: bool,
        config: &RootConfig,
    ) -> Result<Vec<String>, String>;
}

/// Default production builder until Python/Node venv staging is migrated out of `host_deploy`.
#[derive(Debug, Default)]
pub struct UnconfiguredStageBuilder;

impl StageBuilder for UnconfiguredStageBuilder {
    fn build(
        &self,
        _source_root: &Path,
        _release_id: &str,
        _sha: &str,
        _include_bridges: bool,
        _config: &RootConfig,
    ) -> Result<Vec<String>, String> {
        Err(
            "archive validated, but production venv/web staging is not yet enabled in meiva-host-root; use Python host_root during dual-run"
                .to_owned(),
        )
    }
}

/// Test-mode builder (`--supervisor fake`) copying the verified extracted tree into `releases/<id>`.
#[derive(Debug, Default)]
pub struct FakeStageBuilder;

fn copy_dir_all(src: &Path, dst: &Path) -> Result<(), String> {
    fs::create_dir_all(dst).map_err(|err| err.to_string())?;
    for entry_res in fs::read_dir(src).map_err(|err| err.to_string())? {
        let entry = entry_res.map_err(|err| err.to_string())?;
        let ty = entry.file_type().map_err(|err| err.to_string())?;
        let from = entry.path();
        let to = dst.join(entry.file_name());
        if ty.is_dir() {
            copy_dir_all(&from, &to)?;
        } else if ty.is_file() {
            let _ = fs::copy(&from, &to).map_err(|err| err.to_string())?;
        }
    }
    Ok(())
}

impl StageBuilder for FakeStageBuilder {
    fn build(
        &self,
        source_root: &Path,
        release_id: &str,
        _sha: &str,
        include_bridges: bool,
        config: &RootConfig,
    ) -> Result<Vec<String>, String> {
        let layout = HostLayout::new(config.host_home.clone());
        let release_dir = layout.releases_dir().join(release_id);
        if release_dir.exists() {
            fs::remove_dir_all(&release_dir).map_err(|err| err.to_string())?;
        }
        copy_dir_all(source_root, &release_dir)?;
        let bridges = if include_bridges {
            discover_bridges(&config.agents_dir)
                .units
                .into_iter()
                .map(|b| b.label)
                .collect()
        } else {
            Vec::new()
        };
        Ok(bridges)
    }
}

/// Shared runtime collaborators injected into the HTTP server and lifecycle handlers.
pub struct RootRuntime {
    pub config: RootConfig,
    pub supervisor: Arc<dyn ServiceSupervisor>,
    pub prober: Arc<dyn HostProber>,
    pub clock: Arc<dyn Clock>,
    pub stage_builder: Arc<dyn StageBuilder>,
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

fn link_name(link: &Path) -> Option<String> {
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

fn answering_host(rt: &RootRuntime, service: &ServiceRef) -> Option<(u16, HostHealth)> {
    let pid = rt.supervisor.status(service).pid?;
    for port in rt.supervisor.loopback_ports(pid) {
        if let Some(health) = rt.prober.probe_health(port, PROBE_TIMEOUT) {
            if health.name == HOST_NAME
                && crate::fs_ops::resolve_path(Path::new(&health.home))
                    == crate::fs_ops::resolve_path(&rt.config.host_home)
            {
                return Some((port, health));
            }
        }
    }
    None
}

fn web_serves_release(rt: &RootRuntime, service: &ServiceRef, port: u16, release: &Path) -> bool {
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

fn wait_until<F>(clock: &dyn Clock, timeout_s: f64, mut predicate: F) -> bool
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

fn maybe_delay(rt: &RootRuntime) {
    if !rt.op_delay.is_zero() {
        rt.clock.sleep(rt.op_delay);
    }
}

pub fn get_health(rt: &RootRuntime) -> RootHealthReply {
    RootHealthReply {
        ok: true,
        node: rt.config.node.clone(),
        root_pid: rt.root_pid,
        root_sha: rt.root_sha.clone(),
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

fn drain_host_if_running(
    rt: &RootRuntime,
    service: &ServiceRef,
    timeout_s: f64,
) -> Result<DrainOutcome, String> {
    if timeout_s <= 0.0 || rt.supervisor.status(service).state != ServiceState::Running {
        return Ok(DrainOutcome::default());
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
            discover_bridges(&rt.config.agents_dir).units
        } else {
            Vec::new()
        };
        for host_svc in installed.hosts() {
            let outcome = drain_host_if_running(rt, &host_svc.service, req.drain_timeout_s)?;
            degraded.extend(outcome.degraded.clone());
            drain_outcomes.push(outcome);
        }
        for service in stop_order(&installed, &bridges, rt.uid) {
            rt.supervisor.stop(&service)?;
            stopped.push(service.label);
        }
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

fn require_release_serving(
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

fn maybe_switch_harness_current(config: &RootConfig, commit_sha: &str) -> Result<(), String> {
    if config.meiva_harness_executable.is_none() {
        return Ok(());
    }
    let root = config.meiva_home.join("harness");
    let candidate = root.join("releases").join(commit_sha);
    if candidate.is_dir() {
        atomic_symlink(&root.join("current"), &candidate)
            .map_err(|err| format!("failed switching harness current symlink: {err}"))?;
    }
    Ok(())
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
        maybe_switch_harness_current(&rt.config, &commit_sha)?;

        let installed = find_installed(&rt.config.agents_dir, &rt.config.host_home, rt.uid);
        let host_unit = installed
            .hosts()
            .next()
            .ok_or_else(|| "no host service unit installed".to_owned())?;

        let t_host = rt.clock.monotonic_s();
        if rt.supervisor.status(&host_unit.service).state != ServiceState::Running {
            rt.supervisor
                .start(&host_unit.service, Some(&host_unit.path))?;
        }
        let ok = wait_until(rt.clock.as_ref(), req.health_timeout_s, || {
            answering_host(rt, &host_unit.service).is_some()
        });
        if !ok {
            return Err("host health probe failed after start".to_owned());
        }
        let serving = require_release_serving(rt, &host_unit.service, &commit_sha)?;
        let wall_host_ready = rt.clock.now_utc();
        timings.insert(
            "start_host_s".to_owned(),
            Value::from(elapsed_seconds(t_host, rt.clock.monotonic_s())),
        );
        started.push(host_unit.service.label.clone());

        let t_beside = rt.clock.monotonic_s();
        let mut beside_services: Vec<&InstalledService> = installed
            .services
            .iter()
            .filter(|s| s.kind != "host" && s.kind != "web")
            .collect();
        beside_services.extend(installed.services.iter().filter(|s| s.kind == "web"));
        for one in beside_services {
            if rt.supervisor.status(&one.service).state != ServiceState::Running {
                if let Err(err) = rt.supervisor.start(&one.service, Some(&one.path)) {
                    degraded.push(format!("{}: {err}", one.kind));
                    continue;
                }
            }
            started.push(one.service.label.clone());
        }

        let found_bridges = if req.include_bridges {
            discover_bridges(&rt.config.agents_dir)
        } else {
            Default::default()
        };
        if !found_bridges.units.is_empty() {
            let t_bridges = rt.clock.monotonic_s();
            for bridge in &found_bridges.units {
                let ref_svc = ServiceRef {
                    label: bridge.label.clone(),
                    uid: rt.uid,
                };
                if let Err(err) = rt.supervisor.start(&ref_svc, Some(&bridge.plist_path)) {
                    degraded.push(format!("{}: {err}", bridge.label));
                    continue;
                }
                started.push(bridge.label.clone());
            }
            timings.insert(
                "bridges_s".to_owned(),
                Value::from(elapsed_seconds(t_bridges, rt.clock.monotonic_s())),
            );
        }

        let settled = wait_until(rt.clock.as_ref(), req.web_health_timeout_s, || {
            let web_ok = installed
                .services
                .iter()
                .filter(|s| s.kind == "web")
                .all(|s| {
                    let port = s.web_port.unwrap_or(rt.config.web_port);
                    web_serves_release(rt, &s.service, port, &release)
                });
            let beside_ok = installed
                .services
                .iter()
                .filter(|s| s.kind != "host" && s.kind != "web")
                .all(|s| rt.supervisor.status(&s.service).state == ServiceState::Running);
            let bridges_ok = found_bridges.units.iter().all(|b| {
                rt.supervisor
                    .status(&ServiceRef {
                        label: b.label.clone(),
                        uid: rt.uid,
                    })
                    .state
                    == ServiceState::Running
            });
            web_ok && beside_ok && bridges_ok
        });
        if !settled {
            for one in &installed.services {
                if one.kind == "web" {
                    let port = one.web_port.unwrap_or(rt.config.web_port);
                    if !web_serves_release(rt, &one.service, port, &release) {
                        degraded.push(format!(
                            "web: it does not serve /login from {release_name} on port {port}"
                        ));
                    }
                } else if one.kind != "host"
                    && rt.supervisor.status(&one.service).state != ServiceState::Running
                {
                    degraded.push(format!("{}: it is not running", one.kind));
                }
            }
        }
        let wall_services_ready = rt.clock.now_utc();
        timings.insert(
            "start_beside_s".to_owned(),
            Value::from(elapsed_seconds(t_beside, rt.clock.monotonic_s())),
        );
        degraded.extend(found_bridges.unreadable);
        degraded.extend(serving.services_down());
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
    let target_release = crate::fs_ops::resolve_path(&layout.releases_dir().join(&valid_id));
    for link in [layout.current_link(), layout.previous_link()] {
        if let Some(selected) = read_symlink_target(&link) {
            if selected == target_release {
                return Err(StageError::BadRequest(format!(
                    "Cannot restage selected release: {valid_id}"
                )));
            }
        }
    }
    let free_bytes = disk_free_bytes(&layout.deploy_staging_dir())
        .map_err(|err| StageError::Internal(format!("disk space check failed: {err}")))?;
    let required_bytes = rt.config.min_free_mb.saturating_mul(1024 * 1024);
    if free_bytes < required_bytes {
        return Err(StageError::Internal(format!(
            "Insufficient disk space: {free_bytes} bytes free, need {required_bytes}"
        )));
    }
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
        let t_build = rt.clock.monotonic_s();
        let staged_bridges = rt
            .stage_builder
            .build(
                &source_root,
                &valid_id,
                &valid_sha,
                include_bridges,
                &rt.config,
            )
            .map_err(StageError::Internal)?;
        let build_s = elapsed_seconds(t_build, rt.clock.monotonic_s());
        let total_s = elapsed_seconds(t_stage_start, rt.clock.monotonic_s());
        let mut stage_timings = Map::new();
        stage_timings.insert("extract_s".to_owned(), Value::from(extract_s));
        stage_timings.insert("build_s".to_owned(), Value::from(build_s));
        stage_timings.insert("total_s".to_owned(), Value::from(total_s));
        let status_path = layout.deploy_runs_dir().join(format!("{valid_id}.json"));
        record_stage_timings(
            &status_path,
            &valid_id,
            &valid_sha,
            &stage_timings,
            rt.clock.now_utc(),
        );
        Ok(staged_bridges)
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

pub fn activate_release(rt: &RootRuntime, req: &RootActivateRequest) -> RootActivateReply {
    maybe_delay(rt);
    let layout = HostLayout::new(rt.config.host_home.clone());
    let release_id = req.release_id.clone();
    let mut restarted_services = Vec::new();
    let mut restarted_bridges = Vec::new();
    let mut degraded = Vec::new();
    let mut failed_service: Option<&str> = None;
    let mut host_state = "untouched";

    let status_path = layout.deploy_runs_dir().join(format!("{release_id}.json"));
    let _lock = match FileLock::acquire_exclusive(&layout.activation_lock()) {
        Ok(lock) => lock,
        Err(err) => {
            return RootActivateReply {
                node: rt.config.node.clone(),
                ok: false,
                release_id,
                current_release: link_name(&layout.current_link()),
                previous_release: link_name(&layout.previous_link()),
                restarted_services,
                restarted_bridges,
                degraded: Vec::new(),
                error: Some(format!("failed acquiring activation lock: {err}")),
            };
        }
    };

    let t_act_start = rt.clock.monotonic_s();
    let wall_act_start = rt.clock.now_utc();
    let last_stop = read_last_stop(&layout);
    let mut timings = Map::new();
    let mut quiesce_info: Option<Map<String, Value>> = None;
    let mut was_stopped_before = false;
    let mut t_quiesce_start: Option<f64> = None;
    let mut t_stop_start: Option<f64> = None;
    let mut t_host_ready: Option<f64> = None;
    let mut t_services_ready: Option<f64> = None;
    let mut wall_host_ready: Option<SystemTime> = None;
    let mut wall_services_ready: Option<SystemTime> = None;

    let preflight: Result<(PathBuf, String), String> = (|| {
        let valid_id = validate_release_id(&release_id)?;
        let release_dir = layout.releases_dir().join(&valid_id);
        if !release_dir.is_dir() {
            return Err(format!(
                "Staged release not found: {}",
                release_dir.display()
            ));
        }
        let record = read_release_record(&release_dir)?
            .ok_or_else(|| format!("Staged release missing .meiva-release.json: {valid_id}"))?;
        Ok((release_dir, record.commit))
    })();

    let (release_dir, commit_sha) = match preflight {
        Ok(pair) => pair,
        Err(err) => {
            return RootActivateReply {
                node: rt.config.node.clone(),
                ok: false,
                release_id,
                current_release: link_name(&layout.current_link()),
                previous_release: link_name(&layout.previous_link()),
                restarted_services,
                restarted_bridges,
                degraded: Vec::new(),
                error: Some(err),
            };
        }
    };

    let base_extra = base_status_extra(&status_path, &commit_sha);
    let cur_before = read_symlink_target(&layout.current_link()).map(|p| p.display().to_string());
    let prev_before = read_symlink_target(&layout.previous_link()).map(|p| p.display().to_string());
    write_deploy_status(
        &status_path,
        &DeployStatusRecord {
            release_id: &release_id,
            status: "activating",
            current_target: cur_before.as_deref(),
            previous_target: prev_before.as_deref(),
            message: &format!("Activating release {release_id}"),
            degraded: &[],
            now: wall_act_start,
        },
        &base_extra,
    );

    let act_result: Result<(), String> = (|| {
        let installed = find_installed(&rt.config.agents_dir, &rt.config.host_home, rt.uid);
        let hosts: Vec<&InstalledService> = installed.hosts().collect();
        let running_hosts: Vec<&InstalledService> = hosts
            .iter()
            .copied()
            .filter(|h| rt.supervisor.status(&h.service).state == ServiceState::Running)
            .collect();
        was_stopped_before = running_hosts.is_empty();

        if req.force {
            let mut q = Map::new();
            q.insert("forced".to_owned(), Value::from(true));
            q.insert("drained".to_owned(), Value::Null);
            q.insert("remaining_turns".to_owned(), Value::Null);
            quiesce_info = Some(q);
        } else if !running_hosts.is_empty() && req.drain_timeout_s > 0.0 {
            let t_q = rt.clock.monotonic_s();
            t_quiesce_start = Some(t_q);
            let mut drained_all = true;
            let mut total_remaining = 0u64;
            for h in &running_hosts {
                host_state = "asked to stop";
                let outcome = drain_host_if_running(rt, &h.service, req.drain_timeout_s)?;
                if !outcome.quiesced {
                    return Err(format!(
                        "{} runs but does not answer; a forced update does not ask",
                        h.service.label
                    ));
                }
                drained_all &= outcome.drained.unwrap_or(false);
                total_remaining += outcome.remaining_turns.unwrap_or(0);
            }
            timings.insert(
                "quiesce_s".to_owned(),
                Value::from(elapsed_seconds(t_q, rt.clock.monotonic_s())),
            );
            let mut q = Map::new();
            q.insert("forced".to_owned(), Value::from(false));
            q.insert("drained".to_owned(), Value::from(drained_all));
            q.insert("remaining_turns".to_owned(), Value::from(total_remaining));
            quiesce_info = Some(q);
        }

        let t_stop = rt.clock.monotonic_s();
        t_stop_start = Some(t_stop);
        for h in &hosts {
            host_state = "asked to stop";
            rt.supervisor.stop(&h.service)?;
        }
        timings.insert(
            "stop_host_s".to_owned(),
            Value::from(elapsed_seconds(t_stop, rt.clock.monotonic_s())),
        );
        host_state = "stopped";

        let t_switch = rt.clock.monotonic_s();
        let prior = read_symlink_target(&layout.current_link());
        let resolved_new = crate::fs_ops::resolve_path(&release_dir);
        if let Some(prev_target) = prior {
            if prev_target != resolved_new {
                atomic_symlink(&layout.previous_link(), &prev_target)
                    .map_err(|err| format!("failed swapping previous symlink: {err}"))?;
            }
        }
        maybe_switch_harness_current(&rt.config, &commit_sha)?;
        atomic_symlink(&layout.current_link(), &release_dir)
            .map_err(|err| format!("failed swapping current symlink: {err}"))?;
        timings.insert(
            "switch_release_s".to_owned(),
            Value::from(elapsed_seconds(t_switch, rt.clock.monotonic_s())),
        );

        let t_start_host = rt.clock.monotonic_s();
        let host_svc = match hosts.first() {
            Some(one) => one.service.clone(),
            None => ServiceRef {
                label: rt.config.host_label.clone(),
                uid: rt.uid,
            },
        };
        if let Some(host_unit) = hosts.first() {
            let content = fs::read(&host_unit.path).map_err(|err| err.to_string())?;
            let _ = rt.supervisor.reload(&UnitSpec {
                service: host_svc.clone(),
                path: host_unit.path.clone(),
                content,
                mode: 0o600,
            })?;
        } else {
            rt.supervisor.start(&host_svc, None)?;
        }
        restarted_services.push("host".to_owned());
        host_state = "started";

        let healthy = wait_until(rt.clock.as_ref(), req.health_timeout_s, || {
            answering_host(rt, &host_svc)
                .is_some_and(|(_, h)| h.sha.as_deref() == Some(commit_sha.as_str()))
        });
        if !healthy {
            failed_service = Some("host");
            return Err("host health probe failed".to_owned());
        }
        let serving = require_release_serving(rt, &host_svc, &commit_sha)?;
        if serving.no_agent_database_opens {
            failed_service = Some("host");
            return Err(format!(
                "this release opens the database of no Agent here: {}",
                serving.agents_left_out().join("; ")
            ));
        }
        let host_ready_m = rt.clock.monotonic_s();
        t_host_ready = Some(host_ready_m);
        wall_host_ready = Some(rt.clock.now_utc());
        timings.insert(
            "start_host_s".to_owned(),
            Value::from(elapsed_seconds(t_start_host, host_ready_m)),
        );

        let t_beside = rt.clock.monotonic_s();
        for one in &installed.services {
            if one.kind == "host" {
                continue;
            }
            let Ok(content) = fs::read(&one.path) else {
                degraded.push(format!("{}: could not read unit file", one.kind));
                continue;
            };
            if let Err(err) = rt.supervisor.reload(&UnitSpec {
                service: one.service.clone(),
                path: one.path.clone(),
                content,
                mode: 0o600,
            }) {
                degraded.push(format!("{}: {err}", one.kind));
                continue;
            }
            restarted_services.push(one.kind.clone());
        }
        let settled = wait_until(rt.clock.as_ref(), req.web_health_timeout_s, || {
            installed.services.iter().all(|one| {
                if one.kind == "host" {
                    true
                } else if one.kind == "web" {
                    let port = one.web_port.unwrap_or(rt.config.web_port);
                    web_serves_release(rt, &one.service, port, &release_dir)
                } else {
                    rt.supervisor.status(&one.service).state == ServiceState::Running
                }
            })
        });
        if !settled {
            for one in &installed.services {
                if one.kind == "web" {
                    let port = one.web_port.unwrap_or(rt.config.web_port);
                    if !web_serves_release(rt, &one.service, port, &release_dir) {
                        degraded.push(format!(
                            "web: it does not serve /login from {release_id} with HTTP 200"
                        ));
                    }
                } else if one.kind != "host"
                    && rt.supervisor.status(&one.service).state != ServiceState::Running
                {
                    degraded.push(format!("{}: it is not running after its restart", one.kind));
                }
            }
        }
        let services_ready_m = rt.clock.monotonic_s();
        t_services_ready = Some(services_ready_m);
        wall_services_ready = Some(rt.clock.now_utc());
        timings.insert(
            "start_beside_s".to_owned(),
            Value::from(elapsed_seconds(t_beside, services_ready_m)),
        );
        degraded.extend(serving.services_down());
        degraded.extend(serving.agents_left_out());

        let found_bridges = if req.include_bridges {
            discover_bridges(&rt.config.agents_dir)
        } else {
            Default::default()
        };
        degraded.extend(found_bridges.unreadable);
        if !found_bridges.units.is_empty() {
            let t_bridges = rt.clock.monotonic_s();
            let py_bin = bridge_release_python(&rt.config.meiva_home, &release_id)?;
            for bridge in &found_bridges.units {
                if !py_bin.is_file() {
                    degraded.push(format!(
                        "{}: Staged bridge venv not found: {}",
                        bridge.label,
                        py_bin.display()
                    ));
                    continue;
                }
                let updated = match retarget_bridge_plist(bridge, &py_bin) {
                    Ok(bytes) => bytes,
                    Err(err) => {
                        degraded.push(format!("{}: {err}", bridge.label));
                        continue;
                    }
                };
                let ref_svc = ServiceRef {
                    label: bridge.label.clone(),
                    uid: rt.uid,
                };
                if let Err(err) = rt.supervisor.reload(&UnitSpec {
                    service: ref_svc,
                    path: bridge.plist_path.clone(),
                    content: updated,
                    mode: bridge.mode,
                }) {
                    degraded.push(format!("{}: {err}", bridge.label));
                    continue;
                }
                restarted_bridges.push(bridge.label.clone());
            }
            let _ = require_release_serving(rt, &host_svc, &commit_sha)?;
            let t_bridges_end = rt.clock.monotonic_s();
            let bridges_s = elapsed_seconds(t_bridges, t_bridges_end);
            let total_s = elapsed_seconds(t_act_start, t_bridges_end);
            timings.insert("bridges_s".to_owned(), Value::from(bridges_s));
            timings.insert("total_s".to_owned(), Value::from(total_s));
            record_bridge_activation_metrics(
                &layout,
                &release_id,
                bridges_s,
                total_s,
                last_stop.as_ref(),
                rt.clock.now_utc(),
            );
        }
        Ok(())
    })();

    let total_s = elapsed_seconds(t_act_start, rt.clock.monotonic_s());
    timings
        .entry("total_s".to_owned())
        .or_insert_with(|| Value::from(total_s));

    let anchor = if was_stopped_before {
        t_act_start
    } else {
        t_stop_start.unwrap_or(t_act_start)
    };
    let freeze_anchor = t_quiesce_start.unwrap_or(anchor);
    let mut downtime = Map::new();
    downtime.insert(
        "was_stopped_before_activate".to_owned(),
        Value::from(was_stopped_before),
    );
    if let Some(hr) = t_host_ready {
        downtime.insert(
            "host_downtime_s".to_owned(),
            Value::from(elapsed_seconds(anchor, hr)),
        );
        downtime.insert(
            "turn_freeze_s".to_owned(),
            Value::from(elapsed_seconds(freeze_anchor, hr)),
        );
    }
    if let Some(sr) = t_services_ready {
        downtime.insert(
            "service_downtime_s".to_owned(),
            Value::from(elapsed_seconds(anchor, sr)),
        );
    }
    if let Some(prev) = last_stop.as_ref() {
        for (k, v) in build_cross_step_downtime(
            prev,
            wall_host_ready,
            wall_services_ready,
            Some(wall_act_start),
        ) {
            downtime.insert(k, v);
        }
    }

    let mut extra = base_extra;
    extra.insert("timings".to_owned(), Value::Object(timings));
    extra.insert("downtime".to_owned(), Value::Object(downtime));
    if let Some(q) = quiesce_info {
        extra.insert("quiesce".to_owned(), Value::Object(q));
    }
    extra.insert(
        "restarted_services".to_owned(),
        Value::Array(
            restarted_services
                .iter()
                .map(|s| Value::from(s.as_str()))
                .collect(),
        ),
    );
    extra.insert("prune_pending".to_owned(), Value::from(false));

    let cur_after = read_symlink_target(&layout.current_link()).map(|p| p.display().to_string());
    let prev_after = read_symlink_target(&layout.previous_link()).map(|p| p.display().to_string());
    let now = rt.clock.now_utc();

    match act_result {
        Ok(()) => {
            extra.insert("ok".to_owned(), Value::from(true));
            let msg = if degraded.is_empty() {
                format!("Activated release {release_id}")
            } else {
                format!(
                    "Activated release {release_id}; degraded: {}",
                    degraded.join("; ")
                )
            };
            write_deploy_status(
                &status_path,
                &DeployStatusRecord {
                    release_id: &release_id,
                    status: "active",
                    current_target: cur_after.as_deref(),
                    previous_target: prev_after.as_deref(),
                    message: &msg,
                    degraded: &degraded,
                    now,
                },
                &extra,
            );
            clear_last_stop(&layout);
            RootActivateReply {
                node: rt.config.node.clone(),
                ok: true,
                release_id,
                current_release: link_name(&layout.current_link()),
                previous_release: link_name(&layout.previous_link()),
                restarted_services,
                restarted_bridges,
                degraded,
                error: None,
            }
        }
        Err(err) => {
            extra.insert("ok".to_owned(), Value::from(false));
            extra.insert(
                "failed_service".to_owned(),
                match failed_service {
                    Some(s) => Value::from(s),
                    None => Value::Null,
                },
            );
            extra.insert("host_state".to_owned(), Value::from(host_state));
            let msg = format!("{err}. host_state={host_state}");
            write_deploy_status(
                &status_path,
                &DeployStatusRecord {
                    release_id: &release_id,
                    status: "failed",
                    current_target: cur_after.as_deref(),
                    previous_target: prev_after.as_deref(),
                    message: &msg,
                    degraded: &[],
                    now,
                },
                &extra,
            );
            RootActivateReply {
                node: rt.config.node.clone(),
                ok: false,
                release_id,
                current_release: link_name(&layout.current_link()),
                previous_release: link_name(&layout.previous_link()),
                restarted_services,
                restarted_bridges,
                degraded: Vec::new(),
                error: Some(err),
            }
        }
    }
}

/// Atomically roll back to the `previous` release symlink via `activate_release`.
///
/// Proposed addition to `base/api_contracts/host/root.py` at cutover.
pub fn rollback_release(
    rt: &RootRuntime,
    req: RootRollbackRequest,
) -> Result<RootActivateReply, String> {
    let layout = HostLayout::new(rt.config.host_home.clone());
    let prev = read_symlink_target(&layout.previous_link())
        .ok_or_else(|| "no previous release is available for rollback".to_owned())?;
    let prev_id = prev
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .ok_or_else(|| "previous release symlink has no name".to_owned())?;
    let valid_id = validate_release_id(&prev_id)?;
    Ok(activate_release(rt, &req.into_activate_request(valid_id)))
}
