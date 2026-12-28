//! Deploy timing and cross-step downtime persistence matching `deploy_metrics.py` and `fs_ops.py`.

use std::fs;
use std::path::Path;
use std::time::SystemTime;

use serde_json::{Map, Value};

use crate::fs_ops::{
    format_utc_iso, parse_utc_iso, round_ms, wall_elapsed_seconds, write_text_atomic, HostLayout,
};

#[derive(Debug, Clone, Default)]
pub struct DrainOutcome {
    pub degraded: Vec<String>,
    pub quiesced: bool,
    pub started_at: Option<SystemTime>,
    pub elapsed_s: Option<f64>,
    pub drained: Option<bool>,
    pub remaining_turns: Option<u64>,
}

#[derive(Debug, Clone)]
pub struct LastStopRecord {
    pub stopped_at: SystemTime,
    pub quiesce_started_at: Option<SystemTime>,
    pub quiesce_s: Option<f64>,
    pub quiesce_drained: Option<bool>,
    pub quiesce_remaining_turns: Option<u64>,
    pub stop_total_s: Option<f64>,
    pub previous_release: Option<String>,
}

fn non_negative_f64(value: Option<&Value>) -> Option<f64> {
    let n = value?.as_f64()?;
    if n.is_finite() && n >= 0.0 {
        Some(round_ms(n))
    } else {
        None
    }
}

fn non_negative_u64(value: Option<&Value>) -> Option<u64> {
    value?.as_u64()
}

pub fn read_deploy_status(path: &Path) -> Option<Map<String, Value>> {
    let text = fs::read_to_string(path).ok()?;
    let val: Value = serde_json::from_str(&text).ok()?;
    val.as_object().cloned()
}

pub struct DeployStatusRecord<'a> {
    pub release_id: &'a str,
    pub status: &'a str,
    pub current_target: Option<&'a str>,
    pub previous_target: Option<&'a str>,
    pub message: &'a str,
    pub degraded: &'a [String],
    pub now: SystemTime,
}

pub fn write_deploy_status(
    path: &Path,
    record: &DeployStatusRecord<'_>,
    extra: &Map<String, Value>,
) {
    let mut doc = Map::new();
    doc.insert("release_id".to_owned(), Value::from(record.release_id));
    doc.insert("status".to_owned(), Value::from(record.status));
    doc.insert("current_target".to_owned(), opt_str(record.current_target));
    doc.insert(
        "previous_target".to_owned(),
        opt_str(record.previous_target),
    );
    doc.insert("message".to_owned(), Value::from(record.message));
    doc.insert(
        "degraded".to_owned(),
        Value::Array(
            record
                .degraded
                .iter()
                .map(|s| Value::from(s.as_str()))
                .collect(),
        ),
    );
    doc.insert(
        "updated_at".to_owned(),
        Value::from(format_utc_iso(record.now)),
    );
    for (k, v) in extra {
        doc.insert(k.clone(), v.clone());
    }
    if let Ok(serialized) = serde_json::to_string_pretty(&Value::Object(doc)) {
        let _ = write_text_atomic(path, &format!("{serialized}\n"), 0o644);
    }
}

pub fn merge_deploy_status_fields(path: &Path, updates: &Map<String, Value>) {
    let mut doc = read_deploy_status(path).unwrap_or_default();
    for (k, v) in updates {
        doc.insert(k.clone(), v.clone());
    }
    if let Ok(serialized) = serde_json::to_string_pretty(&Value::Object(doc)) {
        let _ = write_text_atomic(path, &format!("{serialized}\n"), 0o644);
    }
}

pub fn record_stage_timings(
    status_path: &Path,
    release_id: &str,
    sha: &str,
    stage_timings: &Map<String, Value>,
    now: SystemTime,
    extra: &Map<String, Value>,
) {
    let mut updates = Map::new();
    updates.insert("release_id".to_owned(), Value::from(release_id));
    updates.insert("commit_sha".to_owned(), Value::from(sha));
    updates.insert(
        "stage_timings".to_owned(),
        Value::Object(stage_timings.clone()),
    );
    updates.insert("staged_at".to_owned(), Value::from(format_utc_iso(now)));
    for (k, v) in extra {
        updates.insert(k.clone(), v.clone());
    }
    merge_deploy_status_fields(status_path, &updates);
}

pub fn base_status_extra(status_path: &Path, commit_sha: &str) -> Map<String, Value> {
    let mut extra = Map::new();
    extra.insert("commit_sha".to_owned(), Value::from(commit_sha));
    if let Some(prior) = read_deploy_status(status_path) {
        if let Some(stage_obj) = prior.get("stage_timings").and_then(Value::as_object) {
            let mut validated = Map::new();
            for (k, v) in stage_obj {
                if let Some(num) = non_negative_f64(Some(v)) {
                    validated.insert(k.clone(), Value::from(num));
                }
            }
            if !validated.is_empty() {
                extra.insert("stage_timings".to_owned(), Value::Object(validated));
            }
        }
        if let Some(staged_at) = prior.get("staged_at").and_then(Value::as_str) {
            extra.insert("staged_at".to_owned(), Value::from(staged_at));
        }
        if let Some(prune) = prior.get("prune").and_then(Value::as_object) {
            extra.insert("prune".to_owned(), Value::Object(prune.clone()));
        }
    }
    extra
}

pub fn write_last_stop(layout: &HostLayout, record: &LastStopRecord) {
    let mut doc = Map::new();
    doc.insert(
        "stopped_at".to_owned(),
        Value::from(format_utc_iso(record.stopped_at)),
    );
    doc.insert(
        "quiesce_started_at".to_owned(),
        match record.quiesce_started_at {
            Some(ts) => Value::from(format_utc_iso(ts)),
            None => Value::Null,
        },
    );
    doc.insert("quiesce_s".to_owned(), opt_f64(record.quiesce_s));
    doc.insert(
        "quiesce_drained".to_owned(),
        match record.quiesce_drained {
            Some(b) => Value::from(b),
            None => Value::Null,
        },
    );
    doc.insert(
        "quiesce_remaining_turns".to_owned(),
        match record.quiesce_remaining_turns {
            Some(n) => Value::from(n),
            None => Value::Null,
        },
    );
    doc.insert("stop_total_s".to_owned(), opt_f64(record.stop_total_s));
    doc.insert(
        "previous_release".to_owned(),
        opt_str(record.previous_release.as_deref()),
    );
    if let Ok(serialized) = serde_json::to_string_pretty(&Value::Object(doc)) {
        let _ = write_text_atomic(&layout.last_stop_path(), &format!("{serialized}\n"), 0o644);
    }
}

pub fn read_last_stop(layout: &HostLayout) -> Option<LastStopRecord> {
    let text = fs::read_to_string(layout.last_stop_path()).ok()?;
    let val: Value = serde_json::from_str(&text).ok()?;
    let obj = val.as_object()?;
    let stopped_at = obj
        .get("stopped_at")
        .and_then(Value::as_str)
        .and_then(parse_utc_iso)?;
    Some(LastStopRecord {
        stopped_at,
        quiesce_started_at: obj
            .get("quiesce_started_at")
            .and_then(Value::as_str)
            .and_then(parse_utc_iso),
        quiesce_s: non_negative_f64(obj.get("quiesce_s")),
        quiesce_drained: obj.get("quiesce_drained").and_then(Value::as_bool),
        quiesce_remaining_turns: non_negative_u64(obj.get("quiesce_remaining_turns")),
        stop_total_s: non_negative_f64(obj.get("stop_total_s")),
        previous_release: obj
            .get("previous_release")
            .and_then(Value::as_str)
            .map(str::to_owned),
    })
}

pub fn clear_last_stop(layout: &HostLayout) {
    let _ = fs::remove_file(layout.last_stop_path());
}

pub fn build_cross_step_downtime(
    last_stop: &LastStopRecord,
    host_ready_at: Option<SystemTime>,
    services_ready_at: Option<SystemTime>,
    activate_started_at: Option<SystemTime>,
) -> Map<String, Value> {
    let mut metrics = Map::new();
    if let Some(act_start) = activate_started_at {
        if let Some(gap) = wall_elapsed_seconds(last_stop.stopped_at, act_start) {
            metrics.insert("pre_activate_gap_s".to_owned(), Value::from(gap));
        }
    }
    if let Some(host_ready) = host_ready_at {
        if let Some(offline) = wall_elapsed_seconds(last_stop.stopped_at, host_ready) {
            metrics.insert("offline_window_s".to_owned(), Value::from(offline));
        }
    }
    if let Some(services_ready) = services_ready_at {
        if let Some(ready) = wall_elapsed_seconds(last_stop.stopped_at, services_ready) {
            metrics.insert("offline_to_services_ready_s".to_owned(), Value::from(ready));
        }
    }
    if let (Some(q_start), Some(host_ready)) = (last_stop.quiesce_started_at, host_ready_at) {
        if let Some(freeze) = wall_elapsed_seconds(q_start, host_ready) {
            metrics.insert("end_to_end_turn_freeze_s".to_owned(), Value::from(freeze));
        }
    }
    metrics
}

pub fn record_stop_metrics(
    layout: &HostLayout,
    drain_outcomes: &[DrainOutcome],
    stopped_at: SystemTime,
    stop_total_s: f64,
    previous_release: Option<String>,
) {
    let mut starts = Vec::new();
    let mut elapsed = Vec::new();
    let mut drained_vals = Vec::new();
    let mut remaining_vals = Vec::new();
    for item in drain_outcomes {
        if !item.quiesced {
            continue;
        }
        if let Some(ts) = item.started_at {
            starts.push(ts);
        }
        if let Some(e) = item.elapsed_s {
            elapsed.push(e);
        }
        if let Some(d) = item.drained {
            drained_vals.push(d);
        }
        if let Some(r) = item.remaining_turns {
            remaining_vals.push(r);
        }
    }
    let record = LastStopRecord {
        stopped_at,
        quiesce_started_at: starts.into_iter().min(),
        quiesce_s: if elapsed.is_empty() {
            None
        } else {
            Some(round_ms(elapsed.into_iter().sum()))
        },
        quiesce_drained: if drained_vals.is_empty() {
            None
        } else {
            Some(drained_vals.into_iter().all(|v| v))
        },
        quiesce_remaining_turns: if remaining_vals.is_empty() {
            None
        } else {
            Some(remaining_vals.into_iter().sum())
        },
        stop_total_s: Some(stop_total_s),
        previous_release,
    };
    write_last_stop(layout, &record);
}

pub fn record_start_metrics(
    layout: &HostLayout,
    release_id: &str,
    last_stop: Option<&LastStopRecord>,
    wall_started_at: SystemTime,
    wall_host_ready: SystemTime,
    wall_services_ready: SystemTime,
    timings: &Map<String, Value>,
) {
    let mut payload = Map::new();
    payload.insert("release_id".to_owned(), Value::from(release_id));
    payload.insert(
        "started_at".to_owned(),
        Value::from(format_utc_iso(wall_started_at)),
    );
    payload.insert(
        "host_ready_at".to_owned(),
        Value::from(format_utc_iso(wall_host_ready)),
    );
    payload.insert(
        "services_ready_at".to_owned(),
        Value::from(format_utc_iso(wall_services_ready)),
    );
    payload.insert("timings".to_owned(), Value::Object(timings.clone()));
    if let Some(prev) = last_stop {
        let downtime =
            build_cross_step_downtime(prev, Some(wall_host_ready), Some(wall_services_ready), None);
        if !downtime.is_empty() {
            payload.insert("downtime".to_owned(), Value::Object(downtime));
        }
    }
    if let Ok(serialized) = serde_json::to_string_pretty(&Value::Object(payload)) {
        let _ = write_text_atomic(&layout.last_start_path(), &format!("{serialized}\n"), 0o644);
    }
    clear_last_stop(layout);
}

pub fn record_bridge_activation_metrics(
    layout: &HostLayout,
    release_id: &str,
    bridges_s: f64,
    total_s: f64,
    last_stop: Option<&LastStopRecord>,
    wall_bridges_end: SystemTime,
) {
    let status_path = layout.deploy_runs_dir().join(format!("{release_id}.json"));
    let doc = read_deploy_status(&status_path).unwrap_or_default();
    let mut timings = doc
        .get("timings")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    timings.insert("bridges_s".to_owned(), Value::from(bridges_s));
    timings.insert("total_s".to_owned(), Value::from(total_s));
    let mut updates = Map::new();
    updates.insert("timings".to_owned(), Value::Object(timings));
    if let Some(raw_downtime) = doc.get("downtime").and_then(Value::as_object) {
        let mut downtime = raw_downtime.clone();
        if let Some(prev_service) = downtime.get("service_downtime_s").and_then(Value::as_f64) {
            downtime.insert(
                "service_downtime_s".to_owned(),
                Value::from(round_ms(prev_service + bridges_s)),
            );
        }
        if let Some(prev_stop) = last_stop {
            if let Some(ready) = wall_elapsed_seconds(prev_stop.stopped_at, wall_bridges_end) {
                downtime.insert("offline_to_services_ready_s".to_owned(), Value::from(ready));
            }
        }
        updates.insert("downtime".to_owned(), Value::Object(downtime));
    }
    merge_deploy_status_fields(&status_path, &updates);
}

fn opt_str(value: Option<&str>) -> Value {
    match value {
        Some(s) => Value::from(s),
        None => Value::Null,
    }
}

fn opt_f64(value: Option<f64>) -> Value {
    match value {
        Some(n) => Value::from(n),
        None => Value::Null,
    }
}
