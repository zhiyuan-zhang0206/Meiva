//! Wire contracts matching `base/api_contracts/host/root.py`, `health.py`, and `peer_exchange.py`.

use serde::{Deserialize, Serialize};

pub const DEFAULT_ROOT_PORT: u16 = 18283;
pub const DEFAULT_HOST_PORT: u16 = 18281;
pub const DEFAULT_BROWSER_PORT: u16 = 8280;
pub const DEFAULT_WEB_PORT: u16 = 8290;
pub const DEFAULT_KEEP_RELEASES: usize = 2;
pub const DEFAULT_MIN_FREE_MB: u64 = 2048;
pub const DEFAULT_MAX_ARCHIVE_BYTES: u64 = 512 * 1024 * 1024;
pub const STOP_UNIT_GRACE_S: f64 = 30.0;

pub const HOST_NAME: &str = "agent_host";
pub const RELEASE_RECORD: &str = ".meiva-release.json";
pub const RELEASE_SCHEMA: &str = "meiva-source-release/v1";

pub const ROOT_HEALTH_PATH: &str = "/root/v1/health";
pub const ROOT_STATUS_PATH: &str = "/root/v1/status";
pub const ROOT_STOP_PATH: &str = "/root/v1/stop";
pub const ROOT_START_PATH: &str = "/root/v1/start";
pub const ROOT_STAGE_PATH: &str = "/root/v1/stage";
pub const ROOT_ACTIVATE_PATH: &str = "/root/v1/activate";
pub const ROOT_ROLLBACK_PATH: &str = "/root/v1/rollback";
pub const HOST_QUIESCE_PATH: &str = "/host-local/quiesce";

pub const ROOT_RELEASE_SHA_HEADER: &str = "X-Meiva-Release-Sha";
pub const ROOT_RELEASE_ID_HEADER: &str = "X-Meiva-Release-Id";

const fn default_true() -> bool {
    true
}

const fn default_drain_timeout_s() -> f64 {
    120.0
}

const fn default_health_timeout_s() -> f64 {
    180.0
}

const fn default_web_health_timeout_s() -> f64 {
    30.0
}

fn is_valid_ident(raw: &str) -> bool {
    let bytes = raw.as_bytes();
    if bytes.is_empty() || bytes.len() > 64 {
        return false;
    }
    if !bytes[0].is_ascii_alphanumeric() {
        return false;
    }
    if !bytes
        .iter()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
    {
        return false;
    }
    !raw.contains("..")
}

/// Validate a release identifier (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, no `..`).
pub fn validate_release_id(raw: &str) -> Result<String, String> {
    if is_valid_ident(raw) {
        Ok(raw.to_owned())
    } else {
        Err(format!("Invalid release_id: {raw:?}"))
    }
}

/// Validate a cluster host/node name using the same rule as release identifiers.
pub fn validate_node_name(raw: &str) -> Result<String, String> {
    if is_valid_ident(raw) {
        Ok(raw.to_owned())
    } else {
        Err(format!("Invalid node name: {raw:?}"))
    }
}

/// Validate a 40-character lowercase hexadecimal Git commit SHA.
pub fn validate_git_sha(raw: &str) -> Result<String, String> {
    let ok = raw.len() == 40
        && raw
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    if ok {
        Ok(raw.to_owned())
    } else {
        Err(format!("Invalid git sha: {raw:?}"))
    }
}

fn validate_non_negative_seconds(name: &str, value: f64) -> Result<(), String> {
    if !value.is_finite() || value < 0.0 {
        return Err(format!("{name} must be a finite number >= 0"));
    }
    Ok(())
}

fn validate_positive_seconds(name: &str, value: f64) -> Result<(), String> {
    if !value.is_finite() || value <= 0.0 {
        return Err(format!("{name} must be a finite number > 0"));
    }
    Ok(())
}

/// Error envelope returned on `/root/v1/*` HTTP error responses.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootErrorReply {
    pub error: String,
}

/// Liveness reply returned by `GET /root/v1/health`.
///
/// Proposed addition to `base/api_contracts/host/root.py` at cutover.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootHealthReply {
    pub ok: bool,
    pub node: String,
    pub root_pid: u32,
    pub root_sha: Option<String>,
}

/// Observed supervisor state for one managed service or external bridge.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootServiceState {
    pub name: String,
    pub label: String,
    pub running: bool,
    pub pid: Option<u32>,
}

/// Snapshot returned by `GET /root/v1/status`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootStatusReply {
    pub node: String,
    pub root_pid: u32,
    pub root_sha: Option<String>,
    pub current_release: Option<String>,
    pub previous_release: Option<String>,
    pub host_healthy: bool,
    pub web_healthy: bool,
    pub services: Vec<RootServiceState>,
    pub bridges: Vec<RootServiceState>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub degraded: Vec<String>,
}

/// Request body for `POST /root/v1/stop` and `POST /root/v1/start`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootLifecycleRequest {
    #[serde(default = "default_true")]
    pub include_bridges: bool,
    #[serde(default = "default_drain_timeout_s")]
    pub drain_timeout_s: f64,
    #[serde(default = "default_health_timeout_s")]
    pub health_timeout_s: f64,
    #[serde(default = "default_web_health_timeout_s")]
    pub web_health_timeout_s: f64,
}

impl Default for RootLifecycleRequest {
    fn default() -> Self {
        Self {
            include_bridges: true,
            drain_timeout_s: default_drain_timeout_s(),
            health_timeout_s: default_health_timeout_s(),
            web_health_timeout_s: default_web_health_timeout_s(),
        }
    }
}

impl RootLifecycleRequest {
    pub fn validate(&self) -> Result<(), String> {
        validate_non_negative_seconds("drain_timeout_s", self.drain_timeout_s)?;
        validate_positive_seconds("health_timeout_s", self.health_timeout_s)?;
        validate_positive_seconds("web_health_timeout_s", self.web_health_timeout_s)?;
        Ok(())
    }
}

/// Lifecycle action identifier in `RootLifecycleReply`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RootAction {
    Stop,
    Start,
}

/// Response body for `POST /root/v1/stop` and `POST /root/v1/start`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootLifecycleReply {
    pub node: String,
    pub ok: bool,
    pub action: RootAction,
    pub stopped_or_started: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub degraded: Vec<String>,
    pub error: Option<String>,
}

/// Response body for `POST /root/v1/stage`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootStageReply {
    pub node: String,
    pub ok: bool,
    pub release_id: String,
    pub sha: String,
    #[serde(default)]
    pub staged_bridges: Vec<String>,
    pub error: Option<String>,
}

/// Request body for `POST /root/v1/activate`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootActivateRequest {
    pub release_id: String,
    #[serde(default = "default_true")]
    pub include_bridges: bool,
    #[serde(default)]
    pub force: bool,
    #[serde(default = "default_drain_timeout_s")]
    pub drain_timeout_s: f64,
    #[serde(default = "default_health_timeout_s")]
    pub health_timeout_s: f64,
    #[serde(default = "default_web_health_timeout_s")]
    pub web_health_timeout_s: f64,
}

impl RootActivateRequest {
    pub fn validate(&self) -> Result<(), String> {
        let _ = validate_release_id(&self.release_id)?;
        validate_non_negative_seconds("drain_timeout_s", self.drain_timeout_s)?;
        validate_positive_seconds("health_timeout_s", self.health_timeout_s)?;
        validate_positive_seconds("web_health_timeout_s", self.web_health_timeout_s)?;
        Ok(())
    }
}

/// Request body for `POST /root/v1/rollback` (targets the `previous` release symlink).
///
/// Proposed addition to `base/api_contracts/host/root.py` at cutover.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootRollbackRequest {
    #[serde(default = "default_true")]
    pub include_bridges: bool,
    #[serde(default)]
    pub force: bool,
    #[serde(default = "default_drain_timeout_s")]
    pub drain_timeout_s: f64,
    #[serde(default = "default_health_timeout_s")]
    pub health_timeout_s: f64,
    #[serde(default = "default_web_health_timeout_s")]
    pub web_health_timeout_s: f64,
}

impl Default for RootRollbackRequest {
    fn default() -> Self {
        Self {
            include_bridges: true,
            force: false,
            drain_timeout_s: default_drain_timeout_s(),
            health_timeout_s: default_health_timeout_s(),
            web_health_timeout_s: default_web_health_timeout_s(),
        }
    }
}

impl RootRollbackRequest {
    pub fn validate(&self) -> Result<(), String> {
        validate_non_negative_seconds("drain_timeout_s", self.drain_timeout_s)?;
        validate_positive_seconds("health_timeout_s", self.health_timeout_s)?;
        validate_positive_seconds("web_health_timeout_s", self.web_health_timeout_s)?;
        Ok(())
    }

    pub fn into_activate_request(self, release_id: String) -> RootActivateRequest {
        RootActivateRequest {
            release_id,
            include_bridges: self.include_bridges,
            force: self.force,
            drain_timeout_s: self.drain_timeout_s,
            health_timeout_s: self.health_timeout_s,
            web_health_timeout_s: self.web_health_timeout_s,
        }
    }
}

/// Response body for `POST /root/v1/activate` and `POST /root/v1/rollback`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RootActivateReply {
    pub node: String,
    pub ok: bool,
    pub release_id: String,
    pub current_release: Option<String>,
    pub previous_release: Option<String>,
    #[serde(default)]
    pub restarted_services: Vec<String>,
    #[serde(default)]
    pub restarted_bridges: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub degraded: Vec<String>,
    pub error: Option<String>,
}

/// Sealed release identity stored at `<release>/.meiva-release.json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReleaseRecord {
    pub schema: String,
    pub commit: String,
    pub code_version: u64,
    pub committed_at: String,
}

impl ReleaseRecord {
    pub fn parse_strict(raw: &str, origin: &str) -> Result<Self, String> {
        let record: Self =
            serde_json::from_str(raw).map_err(|err| format!("{origin}: invalid JSON: {err}"))?;
        if record.schema != RELEASE_SCHEMA {
            return Err(format!(
                "{origin}: schema {:?} is not {RELEASE_SCHEMA}",
                record.schema
            ));
        }
        let _ = validate_git_sha(&record.commit)
            .map_err(|_| format!("{origin}: commit must be 40 lowercase hex digits"))?;
        if record.code_version < 1 {
            return Err(format!("{origin}: code_version must be >= 1"));
        }
        crate::fs_ops::parse_utc_iso_strict(&record.committed_at)
            .ok_or_else(|| format!("{origin}: committed_at must be UTC ISO-8601"))?;
        Ok(record)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SideServiceHealth {
    pub name: String,
    pub state: String,
    #[serde(default)]
    pub reason: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UnstartedAgent {
    pub agent: String,
    pub reason: String,
}

/// Subset of the Host `/healthz` reply inspected by `meiva-host-root`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HostHealth {
    pub name: String,
    pub home: String,
    pub sha: Option<String>,
    #[serde(default)]
    pub side_services: Vec<SideServiceHealth>,
    #[serde(default)]
    pub unstarted_agents: Vec<UnstartedAgent>,
    #[serde(default)]
    pub no_agent_database_opens: bool,
    #[serde(default)]
    pub quiescing: bool,
}

impl HostHealth {
    pub fn services_down(&self) -> Vec<String> {
        self.side_services
            .iter()
            .filter(|s| s.state != "up")
            .map(|s| {
                format!(
                    "{}: {}",
                    s.name,
                    s.reason.as_deref().unwrap_or("still starting")
                )
            })
            .collect()
    }

    pub fn agents_left_out(&self) -> Vec<String> {
        self.unstarted_agents
            .iter()
            .map(|a| format!("agent {}: {}", a.agent, a.reason))
            .collect()
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HostQuiesceRequest {
    #[serde(default, skip_serializing_if = "is_zero")]
    pub timeout_s: f64,
    #[serde(default, skip_serializing_if = "is_false")]
    pub status_only: bool,
}

fn is_zero(v: &f64) -> bool {
    *v == 0.0
}

fn is_false(v: &bool) -> bool {
    !*v
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HostQuiesceReply {
    pub ok: bool,
    pub quiescing: bool,
    pub drained: bool,
    pub running_turns: u64,
    #[serde(default)]
    pub ready_at: Option<String>,
    #[serde(default)]
    pub quiesce_started_at: Option<String>,
}
