//! Release activation workflow with atomic symlink flips, quiesce, bridges, and deploy metrics.

use std::path::{Path, PathBuf};
use std::time::SystemTime;

use serde_json::{Map, Value};

use crate::beside::BesideCore;
use crate::config::{read_release_record, RootConfig};
use crate::fs_ops::{
    atomic_symlink, elapsed_seconds, read_symlink_target, resolve_path, FileLock, HostLayout,
};
use crate::host_units::{
    default_unit_mode, point_path_entry, prepare_release, remove_replaced, PreparedRelease,
};
use crate::lifecycle::{
    answering_host, drain_host_if_running, harness_release, link_name, maybe_delay,
    require_release_serving, switch_harness, wait_until, RootRuntime,
};
use crate::metrics::{
    base_status_extra, build_cross_step_downtime, clear_last_stop, read_last_stop,
    record_bridge_activation_metrics, write_deploy_status, DeployStatusRecord, LastStopRecord,
};
use crate::plist::{
    bridge_release_python, discover_bridges, retarget_bridge_plist, InstalledService,
};
use crate::supervisor::{ServiceRef, ServiceState, UnitSpec};
use crate::wire::{validate_release_id, HostHealth, RootActivateReply, RootActivateRequest};

struct ActivationState {
    release_id: String,
    restarted_services: Vec<String>,
    restarted_bridges: Vec<String>,
    removed_services: Vec<String>,
    degraded: Vec<String>,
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
            removed_services: Vec::new(),
            degraded: Vec::new(),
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
    prepared: &PreparedRelease,
    hosts: &[&InstalledService],
    state: &mut ActivationState,
) -> Result<(), String> {
    let mut running_hosts: Vec<&InstalledService> = Vec::new();
    let mut unknown: Vec<&str> = Vec::new();
    for host in hosts.iter().copied() {
        match rt.supervisor.status(&host.service).state {
            ServiceState::Running => running_hosts.push(host),
            ServiceState::Unknown => unknown.push(&host.service.label),
            ServiceState::Stopped | ServiceState::NotLoaded => {}
        }
    }
    if !unknown.is_empty() && !req.force {
        return Err(format!(
            "whether {} runs is unknown, so its turns could be cut off; a forced update stops it \
             all the same",
            unknown.join(", ")
        ));
    }
    state.was_stopped_before = running_hosts.is_empty();

    if req.force {
        let mut q = Map::new();
        q.insert("forced".to_owned(), Value::from(true));
        q.insert("drained".to_owned(), Value::Null);
        q.insert("remaining_turns".to_owned(), Value::Null);
        state.quiesce_info = Some(q);
    } else if !running_hosts.is_empty() {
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

    prepared.require_unedited()?;
    let t_stop = rt.clock.monotonic_s();
    state.t_stop_start = Some(t_stop);
    if !running_hosts.is_empty() {
        state.host_state = "asked to stop";
    }
    for h in hosts {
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
    config: &RootConfig,
    release_dir: &Path,
    harness: Option<&Path>,
    state: &mut ActivationState,
) -> Result<(), String> {
    let t_switch = rt.clock.monotonic_s();
    // The harness first: when its link cannot be replaced, `previous` still names the release to go
    // back to.
    if let Some(harness) = harness {
        switch_harness(config, harness)?;
    }
    let prior = read_symlink_target(&layout.current_link());
    let resolved_new = resolve_path(release_dir);
    if let Some(prev_target) = prior {
        if prev_target != resolved_new {
            atomic_symlink(&layout.previous_link(), &prev_target)
                .map_err(|err| format!("failed swapping previous symlink: {err}"))?;
        }
    }
    atomic_symlink(&layout.current_link(), release_dir)
        .map_err(|err| format!("failed swapping current symlink: {err}"))?;
    if let Err(err) = point_path_entry(&rt.config.user_home, &layout.current_link()) {
        state.degraded.push(format!("the meiva command: {err}"));
    }
    state.timings.insert(
        "switch_release_s".to_owned(),
        Value::from(elapsed_seconds(t_switch, rt.clock.monotonic_s())),
    );
    Ok(())
}

/// A Host that serves `commit_sha` and opens the database of an Agent, if any Agent has one. An
/// activation asks for this after its restarts and once more at its very end.
fn require_updated(
    rt: &RootRuntime,
    host_svc: &ServiceRef,
    commit_sha: &str,
) -> Result<HostHealth, String> {
    let serving = require_release_serving(rt, host_svc, commit_sha)?;
    if serving.no_agent_database_opens {
        return Err(format!(
            "this release opens the database of no Agent here: {}",
            serving.agents_left_out().join("; ")
        ));
    }
    Ok(serving)
}

fn reload_and_verify_host(
    rt: &RootRuntime,
    layout: &HostLayout,
    req: &RootActivateRequest,
    prepared: &PreparedRelease,
    commit_sha: &str,
    state: &mut ActivationState,
) -> Result<ServiceRef, String> {
    let t_start_host = rt.clock.monotonic_s();
    prepared.units.install_launchers(layout)?;
    let host_unit = prepared
        .units
        .spec_for("host", &rt.config.agents_dir, rt.uid, default_unit_mode())
        .ok_or_else(|| "no host service unit rendered".to_owned())?;
    let host_svc = host_unit.service.clone();
    let _ = rt.supervisor.reload(&host_unit)?;
    state.restarted_services.push("host".to_owned());
    state.host_state = "started";

    let healthy = wait_until(rt.clock.as_ref(), req.health_timeout_s, || {
        answering_host(rt, &host_svc).is_some_and(|(_, h)| h.sha.as_deref() == Some(commit_sha))
    });
    if !healthy {
        return Err("host health probe failed".to_owned());
    }
    let ans = answering_host(rt, &host_svc);
    prepared.require_used_by(ans.as_ref().map(|(p, h)| (*p, h)))?;
    let _ = require_updated(rt, &host_svc, commit_sha)?;
    let host_ready_m = rt.clock.monotonic_s();
    state.t_host_ready = Some(host_ready_m);
    state.wall_host_ready = Some(rt.clock.now_utc());
    state.timings.insert(
        "start_host_s".to_owned(),
        Value::from(elapsed_seconds(t_start_host, host_ready_m)),
    );
    Ok(host_svc)
}

fn reload_beside_services(
    rt: &RootRuntime,
    req: &RootActivateRequest,
    prepared: &PreparedRelease,
    release_dir: &Path,
    host_svc: &ServiceRef,
    commit_sha: &str,
    state: &mut ActivationState,
) -> Result<(), String> {
    let t_beside = rt.clock.monotonic_s();
    let mut beside = BesideCore::new(rt);
    beside.expect_host_services(host_svc);
    if prepared.units.host_permissions_launcher().is_none() {
        let _ = beside.step(
            "permissions-helper",
            rt.helper_converger.converge(release_dir, &prepared.config),
        );
    }
    let specs = prepared
        .units
        .specs(&rt.config.agents_dir, rt.uid, default_unit_mode());
    for (kind, unit) in specs {
        if kind == "host" || !beside.step(&kind, rt.supervisor.reload(&unit)) {
            continue;
        }
        state.restarted_services.push(kind.clone());
        if kind == "web" {
            beside.expect_web(unit.service, prepared.config.web_port, release_dir);
        } else {
            beside.expect_running(kind, unit.service);
        }
    }
    state.degraded.extend(prepared.units.problem_lines());
    state
        .degraded
        .extend(beside.settle(req.web_health_timeout_s));
    let services_ready_m = rt.clock.monotonic_s();
    state.t_services_ready = Some(services_ready_m);
    state.wall_services_ready = Some(rt.clock.now_utc());
    state.timings.insert(
        "start_beside_s".to_owned(),
        Value::from(elapsed_seconds(t_beside, services_ready_m)),
    );
    let serving = require_updated(rt, host_svc, commit_sha)?;
    state.degraded.extend(serving.agents_left_out());
    Ok(())
}

fn reload_bridges(
    rt: &RootRuntime,
    req: &RootActivateRequest,
    prepared: &PreparedRelease,
    host_svc: &ServiceRef,
    commit_sha: &str,
    last_stop: Option<&LastStopRecord>,
    state: &mut ActivationState,
) -> Result<(), String> {
    let layout = HostLayout::new(rt.config.host_home.clone());
    if !req.include_bridges {
        return Ok(());
    }
    let found_bridges = discover_bridges(&rt.config.agents_dir);
    state.degraded.extend(found_bridges.unreadable);
    if found_bridges.units.is_empty() {
        return Ok(());
    }
    let t_bridges = rt.clock.monotonic_s();
    let py_bin = bridge_release_python(&prepared.config.meiva_home, &state.release_id)?;
    let launcher = prepared.units.host_permissions_launcher();
    let mut beside = BesideCore::new(rt);
    for bridge in found_bridges.units {
        let service = ServiceRef {
            label: bridge.label.clone(),
            uid: rt.uid,
        };
        let reload = if py_bin.is_file() {
            retarget_bridge_plist(&bridge, &py_bin, launcher.as_deref()).and_then(|content| {
                rt.supervisor.reload(&UnitSpec {
                    service: service.clone(),
                    path: bridge.plist_path.clone(),
                    content,
                    mode: bridge.mode,
                })
            })
        } else {
            Err(format!(
                "Staged bridge venv not found: {}",
                py_bin.display()
            ))
        };
        if beside.step(&bridge.label, reload) {
            state.restarted_bridges.push(bridge.label.clone());
            beside.expect_running(bridge.label, service);
        }
    }
    state
        .degraded
        .extend(beside.settle(req.web_health_timeout_s));
    let _ = require_updated(rt, host_svc, commit_sha)?;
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
        &layout,
        &state.release_id,
        bridges_s,
        total_s,
        last_stop,
        rt.clock.now_utc(),
    );
    Ok(())
}

/// What the user finds after a failed activation, and how to go on.
fn where_it_stopped(layout: &HostLayout, host_state: &str) -> String {
    let current = link_name(&layout.current_link()).unwrap_or_else(|| "no release".to_owned());
    match host_state {
        "asked to stop" => format!(
            "{current} is active and its Host was asked to stop; run `meiva stop`, then `meiva start`"
        ),
        "stopped" => {
            format!("{current} is active and the Host is stopped; `meiva start` starts it")
        }
        _ => format!("{current} is active"),
    }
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
    extra.insert(
        "removed_services".to_owned(),
        Value::Array(
            state
                .removed_services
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
                // Of the services restarted, only the Host's core can make an activation fail.
                if state.restarted_services.is_empty() {
                    Value::Null
                } else {
                    Value::from("host")
                },
            );
            extra.insert("host_state".to_owned(), Value::from(state.host_state));
            let msg = format!("{err}. {}", where_it_stopped(layout, state.host_state));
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
                msg,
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
        let prepared = prepare_release(
            &release_dir,
            &rt.config,
            rt.unit_renderer.as_ref(),
            rt.supervisor.as_ref(),
            rt.uid,
        )?;
        let harness = harness_release(&prepared.config, &commit_sha)?;
        let hosts: Vec<&InstalledService> = prepared.installed.hosts().collect();
        stop_and_quiesce_hosts(rt, req, &prepared, &hosts, &mut state)?;
        swap_release_symlinks(
            rt,
            &layout,
            &prepared.config,
            &release_dir,
            harness.as_deref(),
            &mut state,
        )?;
        state.removed_services = remove_replaced(
            &prepared.installed,
            &prepared.units,
            rt.supervisor.as_ref(),
            &mut state.degraded,
        )?;
        if prepared.units.host_permissions_launcher().is_some() {
            rt.helper_converger
                .converge(&release_dir, &prepared.config)
                .map_err(|err| format!("permissions-helper: {err}"))?;
        }
        let host_svc =
            reload_and_verify_host(rt, &layout, req, &prepared, &commit_sha, &mut state)?;
        reload_beside_services(
            rt,
            req,
            &prepared,
            &release_dir,
            &host_svc,
            &commit_sha,
            &mut state,
        )?;
        reload_bridges(
            rt,
            req,
            &prepared,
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
