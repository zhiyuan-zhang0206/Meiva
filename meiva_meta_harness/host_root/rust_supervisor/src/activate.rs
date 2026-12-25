//! Release activation workflow with atomic symlink flips, quiesce, bridges, and deploy metrics.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use serde_json::{Map, Value};

use crate::config::read_release_record;
use crate::fs_ops::{
    atomic_symlink, elapsed_seconds, read_symlink_target, resolve_path, FileLock, HostLayout,
};
use crate::lifecycle::{
    answering_host, drain_host_if_running, link_name, maybe_delay, maybe_switch_harness_current,
    require_release_serving, wait_until, web_serves_release, RootRuntime,
};
use crate::metrics::{
    base_status_extra, build_cross_step_downtime, clear_last_stop, read_last_stop,
    record_bridge_activation_metrics, write_deploy_status, DeployStatusRecord, LastStopRecord,
};
use crate::plist::{
    bridge_release_python, discover_bridges, find_installed, retarget_bridge_plist,
    InstalledService, InstalledServices,
};
use crate::supervisor::{ServiceRef, ServiceState, UnitSpec};
use crate::wire::{validate_release_id, RootActivateReply, RootActivateRequest};

struct ActivationState {
    release_id: String,
    restarted_services: Vec<String>,
    restarted_bridges: Vec<String>,
    degraded: Vec<String>,
    failed_service: Option<&'static str>,
    host_state: &'static str,
    timings: Map<String, Value>,
    quiesce_info: Option<Map<String, Value>>,
    was_stopped_before: bool,
    t_act_start: f64,
    wall_act_start: SystemTime,
    t_quiesce_start: Option<f64>,
    t_stop_start: Option<f64>,
    t_host_ready: Option<f64>,
    t_services_ready: Option<f64>,
    wall_host_ready: Option<SystemTime>,
    wall_services_ready: Option<SystemTime>,
}

impl ActivationState {
    fn new(release_id: String, t_act_start: f64, wall_act_start: SystemTime) -> Self {
        Self {
            release_id,
            restarted_services: Vec::new(),
            restarted_bridges: Vec::new(),
            degraded: Vec::new(),
            failed_service: None,
            host_state: "untouched",
            timings: Map::new(),
            quiesce_info: None,
            was_stopped_before: false,
            t_act_start,
            wall_act_start,
            t_quiesce_start: None,
            t_stop_start: None,
            t_host_ready: None,
            t_services_ready: None,
            wall_host_ready: None,
            wall_services_ready: None,
        }
    }

    fn downtime_map(&self, last_stop: Option<&LastStopRecord>) -> Map<String, Value> {
        let anchor = if self.was_stopped_before {
            self.t_act_start
        } else {
            self.t_stop_start.unwrap_or(self.t_act_start)
        };
        let freeze_anchor = self.t_quiesce_start.unwrap_or(anchor);
        let mut downtime = Map::new();
        downtime.insert(
            "was_stopped_before_activate".to_owned(),
            Value::from(self.was_stopped_before),
        );
        if let Some(hr) = self.t_host_ready {
            downtime.insert(
                "host_downtime_s".to_owned(),
                Value::from(elapsed_seconds(anchor, hr)),
            );
            downtime.insert(
                "turn_freeze_s".to_owned(),
                Value::from(elapsed_seconds(freeze_anchor, hr)),
            );
        }
        if let Some(sr) = self.t_services_ready {
            downtime.insert(
                "service_downtime_s".to_owned(),
                Value::from(elapsed_seconds(anchor, sr)),
            );
        }
        if let Some(prev) = last_stop {
            for (k, v) in build_cross_step_downtime(
                prev,
                self.wall_host_ready,
                self.wall_services_ready,
                Some(self.wall_act_start),
            ) {
                downtime.insert(k, v);
            }
        }
        downtime
    }
}

fn failed_reply(
    rt: &RootRuntime,
    layout: &HostLayout,
    release_id: String,
    restarted_services: Vec<String>,
    restarted_bridges: Vec<String>,
    error: String,
) -> RootActivateReply {
    RootActivateReply {
        node: rt.config.node.clone(),
        ok: false,
        release_id,
        current_release: link_name(&layout.current_link()),
        previous_release: link_name(&layout.previous_link()),
        restarted_services,
        restarted_bridges,
        degraded: Vec::new(),
        error: Some(error),
    }
}

fn preflight_release(layout: &HostLayout, release_id: &str) -> Result<(PathBuf, String), String> {
    let valid_id = validate_release_id(release_id)?;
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
}

fn stop_and_quiesce_hosts(
    rt: &RootRuntime,
    req: &RootActivateRequest,
    hosts: &[&InstalledService],
    state: &mut ActivationState,
) -> Result<(), String> {
    let running_hosts: Vec<&InstalledService> = hosts
        .iter()
        .copied()
        .filter(|h| rt.supervisor.status(&h.service).state == ServiceState::Running)
        .collect();
    state.was_stopped_before = running_hosts.is_empty();

    if req.force {
        let mut q = Map::new();
        q.insert("forced".to_owned(), Value::from(true));
        q.insert("drained".to_owned(), Value::Null);
        q.insert("remaining_turns".to_owned(), Value::Null);
        state.quiesce_info = Some(q);
    } else if !running_hosts.is_empty() && req.drain_timeout_s > 0.0 {
        let t_q = rt.clock.monotonic_s();
        state.t_quiesce_start = Some(t_q);
        let mut drained_all = true;
        let mut total_remaining = 0u64;
        for h in &running_hosts {
            state.host_state = "asked to stop";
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
        state.timings.insert(
            "quiesce_s".to_owned(),
            Value::from(elapsed_seconds(t_q, rt.clock.monotonic_s())),
        );
        let mut q = Map::new();
        q.insert("forced".to_owned(), Value::from(false));
        q.insert("drained".to_owned(), Value::from(drained_all));
        q.insert("remaining_turns".to_owned(), Value::from(total_remaining));
        state.quiesce_info = Some(q);
    }

    let t_stop = rt.clock.monotonic_s();
    state.t_stop_start = Some(t_stop);
    for h in hosts {
        state.host_state = "asked to stop";
        rt.supervisor.stop(&h.service)?;
    }
    state.timings.insert(
        "stop_host_s".to_owned(),
        Value::from(elapsed_seconds(t_stop, rt.clock.monotonic_s())),
    );
    state.host_state = "stopped";
    Ok(())
}

fn swap_release_symlinks(
    rt: &RootRuntime,
    layout: &HostLayout,
    release_dir: &Path,
    commit_sha: &str,
    state: &mut ActivationState,
) -> Result<(), String> {
    let t_switch = rt.clock.monotonic_s();
    let prior = read_symlink_target(&layout.current_link());
    let resolved_new = resolve_path(release_dir);
    if let Some(prev_target) = prior {
        if prev_target != resolved_new {
            atomic_symlink(&layout.previous_link(), &prev_target)
                .map_err(|err| format!("failed swapping previous symlink: {err}"))?;
        }
    }
    maybe_switch_harness_current(&rt.config, commit_sha)?;
    atomic_symlink(&layout.current_link(), release_dir)
        .map_err(|err| format!("failed swapping current symlink: {err}"))?;
    state.timings.insert(
        "switch_release_s".to_owned(),
        Value::from(elapsed_seconds(t_switch, rt.clock.monotonic_s())),
    );
    Ok(())
}

fn reload_and_verify_host(
    rt: &RootRuntime,
    req: &RootActivateRequest,
    hosts: &[&InstalledService],
    commit_sha: &str,
    state: &mut ActivationState,
) -> Result<ServiceRef, String> {
    let t_start_host = rt.clock.monotonic_s();
    let host_svc = hosts.first().map_or_else(
        || ServiceRef {
            label: rt.config.host_label.clone(),
            uid: rt.uid,
        },
        |one| one.service.clone(),
    );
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
    state.restarted_services.push("host".to_owned());
    state.host_state = "started";

    let healthy = wait_until(rt.clock.as_ref(), req.health_timeout_s, || {
        answering_host(rt, &host_svc).is_some_and(|(_, h)| h.sha.as_deref() == Some(commit_sha))
    });
    if !healthy {
        state.failed_service = Some("host");
        return Err("host health probe failed".to_owned());
    }
    let serving = require_release_serving(rt, &host_svc, commit_sha)?;
    if serving.no_agent_database_opens {
        state.failed_service = Some("host");
        return Err(format!(
            "this release opens the database of no Agent here: {}",
            serving.agents_left_out().join("; ")
        ));
    }
    let host_ready_m = rt.clock.monotonic_s();
    state.t_host_ready = Some(host_ready_m);
    state.wall_host_ready = Some(rt.clock.now_utc());
    state.timings.insert(
        "start_host_s".to_owned(),
        Value::from(elapsed_seconds(t_start_host, host_ready_m)),
    );
    state.degraded.extend(serving.services_down());
    state.degraded.extend(serving.agents_left_out());
    Ok(host_svc)
}

fn reload_beside_services(
    rt: &RootRuntime,
    req: &RootActivateRequest,
    installed: &InstalledServices,
    release_dir: &Path,
    state: &mut ActivationState,
) {
    let t_beside = rt.clock.monotonic_s();
    for one in &installed.services {
        if one.kind == "host" {
            continue;
        }
        let Ok(content) = fs::read(&one.path) else {
            state
                .degraded
                .push(format!("{}: could not read unit file", one.kind));
            continue;
        };
        if let Err(err) = rt.supervisor.reload(&UnitSpec {
            service: one.service.clone(),
            path: one.path.clone(),
            content,
            mode: 0o600,
        }) {
            state.degraded.push(format!("{}: {err}", one.kind));
            continue;
        }
        state.restarted_services.push(one.kind.clone());
    }
    let settled = wait_until(rt.clock.as_ref(), req.web_health_timeout_s, || {
        installed.services.iter().all(|one| {
            if one.kind == "host" {
                true
            } else if one.kind == "web" {
                let port = one.web_port.unwrap_or(rt.config.web_port);
                web_serves_release(rt, &one.service, port, release_dir)
            } else {
                rt.supervisor.status(&one.service).state == ServiceState::Running
            }
        })
    });
    if !settled {
        for one in &installed.services {
            if one.kind == "web" {
                let port = one.web_port.unwrap_or(rt.config.web_port);
                if !web_serves_release(rt, &one.service, port, release_dir) {
                    state.degraded.push(format!(
                        "web: it does not serve /login from {} with HTTP 200",
                        state.release_id
                    ));
                }
            } else if one.kind != "host"
                && rt.supervisor.status(&one.service).state != ServiceState::Running
            {
                state
                    .degraded
                    .push(format!("{}: it is not running after its restart", one.kind));
            }
        }
    }
    let services_ready_m = rt.clock.monotonic_s();
    state.t_services_ready = Some(services_ready_m);
    state.wall_services_ready = Some(rt.clock.now_utc());
    state.timings.insert(
        "start_beside_s".to_owned(),
        Value::from(elapsed_seconds(t_beside, services_ready_m)),
    );
}

fn reload_bridges(
    rt: &RootRuntime,
    layout: &HostLayout,
    req: &RootActivateRequest,
    host_svc: &ServiceRef,
    commit_sha: &str,
    last_stop: Option<&LastStopRecord>,
    state: &mut ActivationState,
) -> Result<(), String> {
    if !req.include_bridges {
        return Ok(());
    }
    let found_bridges = discover_bridges(&rt.config.agents_dir);
    state.degraded.extend(found_bridges.unreadable);
    if found_bridges.units.is_empty() {
        return Ok(());
    }
    let t_bridges = rt.clock.monotonic_s();
    let py_bin = bridge_release_python(&rt.config.meiva_home, &state.release_id)?;
    for bridge in &found_bridges.units {
        if !py_bin.is_file() {
            state.degraded.push(format!(
                "{}: Staged bridge venv not found: {}",
                bridge.label,
                py_bin.display()
            ));
            continue;
        }
        let updated = match retarget_bridge_plist(bridge, &py_bin) {
            Ok(bytes) => bytes,
            Err(err) => {
                state.degraded.push(format!("{}: {err}", bridge.label));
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
            state.degraded.push(format!("{}: {err}", bridge.label));
            continue;
        }
        state.restarted_bridges.push(bridge.label.clone());
    }
    let _ = require_release_serving(rt, host_svc, commit_sha)?;
    let t_bridges_end = rt.clock.monotonic_s();
    let bridges_s = elapsed_seconds(t_bridges, t_bridges_end);
    let total_s = elapsed_seconds(state.t_act_start, t_bridges_end);
    state
        .timings
        .insert("bridges_s".to_owned(), Value::from(bridges_s));
    state
        .timings
        .insert("total_s".to_owned(), Value::from(total_s));
    record_bridge_activation_metrics(
        layout,
        &state.release_id,
        bridges_s,
        total_s,
        last_stop,
        rt.clock.now_utc(),
    );
    Ok(())
}

fn finalize_activation(
    rt: &RootRuntime,
    layout: &HostLayout,
    status_path: &Path,
    mut extra: Map<String, Value>,
    last_stop: Option<&LastStopRecord>,
    mut state: ActivationState,
    result: Result<(), String>,
) -> RootActivateReply {
    let total_s = elapsed_seconds(state.t_act_start, rt.clock.monotonic_s());
    state
        .timings
        .entry("total_s".to_owned())
        .or_insert_with(|| Value::from(total_s));
    let downtime = state.downtime_map(last_stop);
    extra.insert("timings".to_owned(), Value::Object(state.timings));
    extra.insert("downtime".to_owned(), Value::Object(downtime));
    if let Some(q) = state.quiesce_info {
        extra.insert("quiesce".to_owned(), Value::Object(q));
    }
    extra.insert(
        "restarted_services".to_owned(),
        Value::Array(
            state
                .restarted_services
                .iter()
                .map(|s| Value::from(s.as_str()))
                .collect(),
        ),
    );
    extra.insert("prune_pending".to_owned(), Value::from(false));

    let cur_after = read_symlink_target(&layout.current_link()).map(|p| p.display().to_string());
    let prev_after = read_symlink_target(&layout.previous_link()).map(|p| p.display().to_string());
    let now = rt.clock.now_utc();

    match result {
        Ok(()) => {
            extra.insert("ok".to_owned(), Value::from(true));
            let msg = if state.degraded.is_empty() {
                format!("Activated release {}", state.release_id)
            } else {
                format!(
                    "Activated release {}; degraded: {}",
                    state.release_id,
                    state.degraded.join("; ")
                )
            };
            write_deploy_status(
                status_path,
                &DeployStatusRecord {
                    release_id: &state.release_id,
                    status: "active",
                    current_target: cur_after.as_deref(),
                    previous_target: prev_after.as_deref(),
                    message: &msg,
                    degraded: &state.degraded,
                    now,
                },
                &extra,
            );
            clear_last_stop(layout);
            RootActivateReply {
                node: rt.config.node.clone(),
                ok: true,
                release_id: state.release_id,
                current_release: link_name(&layout.current_link()),
                previous_release: link_name(&layout.previous_link()),
                restarted_services: state.restarted_services,
                restarted_bridges: state.restarted_bridges,
                degraded: state.degraded,
                error: None,
            }
        }
        Err(err) => {
            extra.insert("ok".to_owned(), Value::from(false));
            extra.insert(
                "failed_service".to_owned(),
                state.failed_service.map_or(Value::Null, Value::from),
            );
            extra.insert("host_state".to_owned(), Value::from(state.host_state));
            let msg = format!("{err}. host_state={}", state.host_state);
            write_deploy_status(
                status_path,
                &DeployStatusRecord {
                    release_id: &state.release_id,
                    status: "failed",
                    current_target: cur_after.as_deref(),
                    previous_target: prev_after.as_deref(),
                    message: &msg,
                    degraded: &[],
                    now,
                },
                &extra,
            );
            failed_reply(
                rt,
                layout,
                state.release_id,
                state.restarted_services,
                state.restarted_bridges,
                err,
            )
        }
    }
}

pub fn activate_release(rt: &RootRuntime, req: &RootActivateRequest) -> RootActivateReply {
    maybe_delay(rt);
    let layout = HostLayout::new(rt.config.host_home.clone());
    let release_id = req.release_id.clone();
    let status_path = layout.deploy_runs_dir().join(format!("{release_id}.json"));
    let _lock = match FileLock::acquire_exclusive(&layout.activation_lock()) {
        Ok(lock) => lock,
        Err(err) => {
            return failed_reply(
                rt,
                &layout,
                release_id,
                Vec::new(),
                Vec::new(),
                format!("failed acquiring activation lock: {err}"),
            );
        }
    };

    let t_act_start = rt.clock.monotonic_s();
    let wall_act_start = rt.clock.now_utc();
    let last_stop = read_last_stop(&layout);
    let (release_dir, commit_sha) = match preflight_release(&layout, &release_id) {
        Ok(pair) => pair,
        Err(err) => {
            return failed_reply(rt, &layout, release_id, Vec::new(), Vec::new(), err);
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

    let mut state = ActivationState::new(release_id, t_act_start, wall_act_start);
    let act_result = (|| -> Result<(), String> {
        let installed = find_installed(&rt.config.agents_dir, &rt.config.host_home, rt.uid);
        let hosts: Vec<&InstalledService> = installed.hosts().collect();
        stop_and_quiesce_hosts(rt, req, &hosts, &mut state)?;
        swap_release_symlinks(rt, &layout, &release_dir, &commit_sha, &mut state)?;
        let host_svc = reload_and_verify_host(rt, req, &hosts, &commit_sha, &mut state)?;
        reload_beside_services(rt, req, &installed, &release_dir, &mut state);
        reload_bridges(
            rt,
            &layout,
            req,
            &host_svc,
            &commit_sha,
            last_stop.as_ref(),
            &mut state,
        )
    })();

    finalize_activation(
        rt,
        &layout,
        &status_path,
        base_extra,
        last_stop.as_ref(),
        state,
        act_result,
    )
}
