//! Release unit rendering (`host preflight`), validation, launcher install, and replacement cleanup.

use std::collections::{BTreeMap, HashSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use plist::Value as PlistValue;
use serde::Deserialize;

use crate::config::{reload_root_config, RootConfig};
use crate::fs_ops::{atomic_symlink, resolve_path, write_bytes_atomic, HostLayout};
use crate::plist::{
    find_installed, parse_plist_dict, service_kind, uses_permissions_launcher, InstalledServices,
};
use crate::release_package::release_package;
use crate::stage_builder::DEFAULT_STAGE_TIMEOUT;
use crate::subprocess::{format_failure_detail, run_bounded, Ended, Finished, MAX_OUTPUT_BYTES};
use crate::supervisor::{ServiceRef, ServiceState, ServiceSupervisor, UnitSpec};
use crate::wire::HostHealth;

/// Matches `DEPLOY_PREFLIGHT_TIMEOUT_S` in `base/host/env/process_lifecycle.py`.
pub const DEFAULT_PREFLIGHT_TIMEOUT: Duration = Duration::from_secs(60);

static SCRATCH_SEQ: AtomicU64 = AtomicU64::new(0);

pub const fn default_unit_mode() -> u32 {
    if cfg!(target_os = "macos") {
        0o600
    } else {
        0o644
    }
}

/// One rendered service definition from `python -m <package>.deploy_tools host preflight`.
#[derive(Debug, Clone, Deserialize)]
pub struct RenderedUnit {
    pub kind: String,
    pub label: String,
    pub plist: String,
}

/// What a release puts on this host to run: service definitions, launchers, and degraded problems.
///
/// Extra fields are accepted so newer releases can add metadata without breaking an older root.
#[derive(Debug, Clone, Deserialize)]
pub struct HostUnits {
    pub units: Vec<RenderedUnit>,
    #[serde(default)]
    pub launchers: BTreeMap<String, String>,
    #[serde(default)]
    pub problems: BTreeMap<String, String>,
}

impl HostUnits {
    /// Validate unit invariants and ownership against `host_home` and `expected_host_label`.
    pub fn validate_for_home(
        &self,
        host_home: &Path,
        expected_host_label: &str,
    ) -> Result<(), String> {
        let mut host_label: Option<&str> = None;
        let mut kinds: HashSet<&str> = HashSet::new();
        let mut labels: HashSet<&str> = HashSet::new();
        let mut strangers: Vec<&str> = Vec::new();
        let mut host_count = 0usize;

        for unit in &self.units {
            if unit.kind == "host" {
                host_count += 1;
                host_label = Some(unit.label.as_str());
            }
            if !kinds.insert(unit.kind.as_str()) || !labels.insert(unit.label.as_str()) {
                return Err("two services have the same kind or the same label".to_owned());
            }
            let dict = parse_plist_dict(unit.plist.as_bytes())?;
            if dict.get("Label").and_then(PlistValue::as_string) != Some(unit.label.as_str()) {
                return Err(format!(
                    "{}: the definition is for another label",
                    unit.kind
                ));
            }
            if service_kind(&dict, host_home).as_deref() != Some(unit.kind.as_str()) {
                strangers.push(unit.kind.as_str());
            }
        }
        if host_count != 1 {
            return Err("there must be exactly one Host".to_owned());
        }
        if !strangers.is_empty() {
            return Err(format!(
                "{}: the definition does not run from {}",
                strangers.join(", "),
                host_home.display()
            ));
        }
        if host_label != Some(expected_host_label) {
            return Err(format!(
                "release labels the Host {}, not {expected_host_label} as host.json does",
                host_label.unwrap_or("<missing>")
            ));
        }
        Ok(())
    }

    pub fn host_uses_permissions_launcher(&self) -> bool {
        self.units
            .iter()
            .find(|unit| unit.kind == "host")
            .is_some_and(|unit| uses_permissions_launcher(unit.plist.as_bytes()))
    }

    pub fn problem_lines(&self) -> Vec<String> {
        self.problems
            .iter()
            .map(|(kind, reason)| format!("{kind}: {reason}"))
            .collect()
    }

    pub fn spec_for(&self, kind: &str, agents_dir: &Path, uid: u32, mode: u32) -> Option<UnitSpec> {
        let unit = self.units.iter().find(|u| u.kind == kind)?;
        Some(UnitSpec {
            service: ServiceRef {
                label: unit.label.clone(),
                uid,
            },
            path: agents_dir.join(format!("{}.plist", unit.label)),
            content: unit.plist.as_bytes().to_vec(),
            mode,
        })
    }

    pub fn specs(&self, agents_dir: &Path, uid: u32, mode: u32) -> Vec<(String, UnitSpec)> {
        self.units
            .iter()
            .map(|unit| {
                (
                    unit.kind.clone(),
                    UnitSpec {
                        service: ServiceRef {
                            label: unit.label.clone(),
                            uid,
                        },
                        path: agents_dir.join(format!("{}.plist", unit.label)),
                        content: unit.plist.as_bytes().to_vec(),
                        mode,
                    },
                )
            })
            .collect()
    }

    pub fn install_launchers(&self, layout: &HostLayout) -> Result<(), String> {
        let bin_dir = layout.bin_dir();
        for (name, text) in &self.launchers {
            let path = bin_dir.join(name);
            let data = text.as_bytes();
            let unchanged = path.is_file() && fs::read(&path).is_ok_and(|cur| cur == data);
            if !unchanged {
                write_bytes_atomic(&path, data, 0o755)
                    .map_err(|err| format!("failed installing launcher {name}: {err}"))?;
            }
        }
        Ok(())
    }
}

/// Strategy for rendering a release's `HostUnits` from the current `host.json`.
pub trait ReleaseUnitRenderer: Send + Sync {
    fn render(&self, release_dir: &Path, config: &RootConfig) -> Result<HostUnits, String>;
}

struct ScratchDirGuard(PathBuf);

impl Drop for ScratchDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Production renderer invoking `<release>/.venv/bin/python -m <package>.deploy_tools host preflight`.
#[derive(Debug, Clone)]
pub struct SubprocessUnitRenderer {
    timeout: Duration,
}

impl Default for SubprocessUnitRenderer {
    fn default() -> Self {
        Self {
            timeout: DEFAULT_PREFLIGHT_TIMEOUT,
        }
    }
}

impl SubprocessUnitRenderer {
    pub fn new(timeout: Duration) -> Self {
        Self { timeout }
    }
}

impl ReleaseUnitRenderer for SubprocessUnitRenderer {
    fn render(&self, release_dir: &Path, config: &RootConfig) -> Result<HostUnits, String> {
        let release = fs::canonicalize(release_dir).unwrap_or_else(|_| release_dir.to_path_buf());
        let python = release.join(".venv").join("bin").join("python");
        let staging = HostLayout::new(config.host_home.clone()).deploy_staging_dir();
        fs::create_dir_all(&staging)
            .map_err(|err| format!("failed creating staging dir {}: {err}", staging.display()))?;
        let seq = SCRATCH_SEQ.fetch_add(1, Ordering::Relaxed);
        let scratch = staging.join(format!(".units-{}-{seq}", std::process::id()));
        fs::create_dir_all(&scratch)
            .map_err(|err| format!("failed creating preflight scratch dir: {err}"))?;
        let _guard = ScratchDirGuard(scratch.clone());
        let out_path = scratch.join("units.json");
        let preflight_meiva_home = scratch.join("meiva");

        let mut cmd = Command::new(&python);
        let _ = cmd
            .args(["-I", "-B", "-X", "utf8", "-m"])
            .arg(format!("{}.deploy_tools", release_package(&release)))
            .args(["host", "preflight", "--home"])
            .arg(&config.host_home)
            .arg("--out")
            .arg(&out_path)
            .current_dir(&release)
            .env("HOME", &config.user_home)
            .env("MEIVA_NODE_HOME", &config.host_home)
            .env("MEIVA_HOME", &preflight_meiva_home);

        if let Some(extra_path) = &config.extra_path {
            let _ = cmd.env("PATH", extra_path);
        } else if let Ok(path) = env::var("PATH") {
            let _ = cmd.env("PATH", path);
        }
        for (key, value) in &config.env {
            let _ = cmd.env(key, value);
        }

        let run = run_bounded(&mut cmd, self.timeout, MAX_OUTPUT_BYTES)?;
        match run.ended {
            Ended::Exited(0) => {}
            Ended::Exited(code) => {
                let line = last_line(&run).unwrap_or_else(|| format!("exit={code}"));
                return Err(format!("host preflight failed: {line}"));
            }
            ended => {
                return Err(format!(
                    "host preflight {ended} ({})",
                    format_failure_detail(&run.stdout, &run.stderr)
                ));
            }
        }

        let raw = fs::read(&out_path).map_err(|_| {
            format!(
                "{} does not say which services it runs (no answer)",
                release
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("release")
            )
        })?;
        let units: HostUnits = serde_json::from_slice(&raw).map_err(|err| {
            format!(
                "{} does not say which services it runs ({err})",
                release
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("release")
            )
        })?;
        units.validate_for_home(&config.host_home, &config.host_label)?;
        Ok(units)
    }
}

/// Test-mode renderer (`--supervisor fake`) reflecting the already-installed plists for `host_home`.
#[derive(Debug, Default)]
pub struct FakeUnitRenderer;

impl ReleaseUnitRenderer for FakeUnitRenderer {
    fn render(&self, _release_dir: &Path, config: &RootConfig) -> Result<HostUnits, String> {
        let installed = find_installed(&config.agents_dir, &config.host_home, unsafe {
            libc::geteuid()
        });
        let units: Vec<RenderedUnit> = installed
            .services
            .into_iter()
            .filter_map(|one| {
                let plist = fs::read_to_string(&one.path).ok()?;
                Some(RenderedUnit {
                    kind: one.kind,
                    label: one.service.label,
                    plist,
                })
            })
            .collect();
        let host_units = HostUnits {
            units,
            launchers: BTreeMap::new(),
            problems: BTreeMap::new(),
        };
        host_units.validate_for_home(&config.host_home, &config.host_label)?;
        Ok(host_units)
    }
}

/// Snapshot of `host.json`, rendered `HostUnits`, and currently installed services for one op.
pub struct PreparedRelease {
    pub config_path: PathBuf,
    pub config_bytes: Vec<u8>,
    pub config: RootConfig,
    pub units: HostUnits,
    pub installed: InstalledServices,
}

impl PreparedRelease {
    pub fn require_unedited(&self) -> Result<(), String> {
        let now = fs::read(&self.config_path)
            .map_err(|err| format!("failed reading {}: {err}", self.config_path.display()))?;
        if now != self.config_bytes {
            return Err("host.json was edited while this operation ran; run `meiva stop`, then `meiva start`".to_owned());
        }
        Ok(())
    }

    pub fn require_used_by(&self, answering: Option<(u16, &HostHealth)>) -> Result<(), String> {
        self.require_unedited()?;
        if let Some((port, _)) = answering {
            if port != self.config.local_port {
                return Err(format!(
                    "the Host answers on port {port}, not {} as host.json now says; run `meiva stop`, then `meiva start`",
                    self.config.local_port
                ));
            }
        }
        Ok(())
    }
}

/// Refuse labels currently owned by a plist or loaded service belonging to another host home.
pub fn require_free_labels(
    units: &HostUnits,
    installed: &InstalledServices,
    supervisor: &dyn ServiceSupervisor,
    agents_dir: &Path,
    uid: u32,
) -> Result<(), String> {
    let own: HashSet<&str> = installed
        .services
        .iter()
        .map(|s| s.service.label.as_str())
        .collect();
    let mut taken: Vec<&str> = Vec::new();
    for unit in &units.units {
        if own.contains(unit.label.as_str()) {
            continue;
        }
        let path = agents_dir.join(format!("{}.plist", unit.label));
        let svc = ServiceRef {
            label: unit.label.clone(),
            uid,
        };
        if path.exists()
            || fs::symlink_metadata(&path).is_ok()
            || supervisor.status(&svc).state != ServiceState::NotLoaded
        {
            taken.push(unit.label.as_str());
        }
    }
    if !taken.is_empty() {
        return Err(format!(
            "{}: a service that is not of this Host home has this label. Give another label in host.json, or remove that service",
            taken.join(", ")
        ));
    }
    Ok(())
}

/// Read `host.json`, render units from `release_dir`, verify no concurrent edit, and check labels.
pub fn prepare_release(
    release_dir: &Path,
    startup_config: &RootConfig,
    renderer: &dyn ReleaseUnitRenderer,
    supervisor: &dyn ServiceSupervisor,
    uid: u32,
) -> Result<PreparedRelease, String> {
    let layout = HostLayout::new(startup_config.host_home.clone());
    let config_path = layout.config_path();
    let before = fs::read(&config_path)
        .map_err(|err| format!("failed reading {}: {err}", config_path.display()))?;
    let config = reload_root_config(startup_config)?;
    let units = renderer.render(release_dir, &config)?;
    units.validate_for_home(&config.host_home, &config.host_label)?;
    let after = fs::read(&config_path)
        .map_err(|err| format!("failed reading {}: {err}", config_path.display()))?;
    if after != before {
        return Err("host.json was edited while it was read; run this again".to_owned());
    }
    let installed = find_installed(&startup_config.agents_dir, &startup_config.host_home, uid);
    require_free_labels(
        &units,
        &installed,
        supervisor,
        &startup_config.agents_dir,
        uid,
    )?;
    Ok(PreparedRelease {
        config_path,
        config_bytes: before,
        config,
        units,
        installed,
    })
}

/// Stop and remove installed services no longer named in `units` (unless listed in `problems`).
pub fn remove_replaced(
    installed: &InstalledServices,
    units: &HostUnits,
    supervisor: &dyn ServiceSupervisor,
    degraded: &mut Vec<String>,
) -> Result<Vec<String>, String> {
    let labels: HashSet<&str> = units.units.iter().map(|u| u.label.as_str()).collect();
    let mut removed = Vec::new();
    for one in &installed.services {
        if labels.contains(one.service.label.as_str()) || units.problems.contains_key(&one.kind) {
            continue;
        }
        if one.kind == "host" {
            supervisor.stop(&one.service)?;
            supervisor.remove(&one.service, Some(&one.path))?;
            removed.push(one.kind.clone());
            continue;
        }
        match supervisor
            .stop(&one.service)
            .and_then(|()| supervisor.remove(&one.service, Some(&one.path)))
        {
            Ok(()) => removed.push(one.kind.clone()),
            Err(err) => degraded.push(format!("removing {}: {err}", one.kind)),
        }
    }
    Ok(removed)
}

/// Matches `ReconcileResult.status` in `desktop/permissions_helper/lifecycle.py`.
const HELPER_SUCCESS_STATUSES: &[&str] = &[
    "current",
    "rebuilt",
    "reloaded",
    "not_applicable",
    "skipped_unprovisioned",
];

/// Strategy for converging `MeivaPermissionsHelper.app` during service startup.
pub trait PermissionsHelperConverger: Send + Sync {
    fn converge(&self, release_dir: &Path, config: &RootConfig) -> Result<(), String>;
}

/// No-op converger for non-launchd supervisors (`systemd`, `fake`) and isolated tests.
#[derive(Debug, Default)]
pub struct NoopPermissionsHelperConverger;

impl PermissionsHelperConverger for NoopPermissionsHelperConverger {
    fn converge(&self, _release_dir: &Path, _config: &RootConfig) -> Result<(), String> {
        Ok(())
    }
}

/// Returns true only on macOS when `agents_dir` resolves to `<user_home>/Library/LaunchAgents`.
pub fn should_converge_permissions_helper(
    is_macos: bool,
    agents_dir: &Path,
    user_home: &Path,
) -> bool {
    is_macos && resolve_path(agents_dir) == resolve_path(&user_home.join("Library/LaunchAgents"))
}

/// The last line of stderr, where a failure is explained, or else of stdout.
fn last_line(run: &Finished) -> Option<String> {
    [&run.stderr, &run.stdout].into_iter().find_map(|stream| {
        String::from_utf8_lossy(stream)
            .lines()
            .rev()
            .map(str::trim)
            .find(|line| !line.is_empty())
            .map(str::to_owned)
    })
}

fn parse_helper_status(out_path: &Path, run: &Finished) -> Result<(), String> {
    let Ended::Exited(code) = run.ended else {
        return Err(format!(
            "{} ({})",
            run.ended,
            format_failure_detail(&run.stdout, &run.stderr)
        ));
    };
    if let Ok(raw) = fs::read(out_path) {
        if let Ok(serde_json::Value::Object(map)) =
            serde_json::from_slice::<serde_json::Value>(&raw)
        {
            let status = map.get("status").and_then(serde_json::Value::as_str);
            if code == 0 && status.is_some_and(|s| HELPER_SUCCESS_STATUSES.contains(&s)) {
                return Ok(());
            }
            if status == Some("error") {
                if let Some(error) = map
                    .get("error")
                    .and_then(serde_json::Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                {
                    return Err(error.to_owned());
                }
            }
        }
    }
    if code != 0 {
        let line = last_line(run).unwrap_or_else(|| "no output".to_owned());
        return Err(format!("exit={code}: {line}"));
    }
    Err("invalid helper response".to_owned())
}

/// Production macOS launchd converger invoking the target release's `permissions_helper converge`.
#[derive(Debug, Clone)]
pub struct LaunchdPermissionsHelperConverger {
    timeout: Duration,
}

impl Default for LaunchdPermissionsHelperConverger {
    fn default() -> Self {
        Self {
            timeout: DEFAULT_STAGE_TIMEOUT,
        }
    }
}

impl LaunchdPermissionsHelperConverger {
    pub fn new(timeout: Duration) -> Self {
        Self { timeout }
    }

    fn run_converge(&self, release_dir: &Path, config: &RootConfig) -> Result<(), String> {
        let release = fs::canonicalize(release_dir).unwrap_or_else(|_| release_dir.to_path_buf());
        let python = release.join(".venv").join("bin").join("python");
        let staging = HostLayout::new(config.host_home.clone()).deploy_staging_dir();
        fs::create_dir_all(&staging)
            .map_err(|err| format!("failed creating staging dir {}: {err}", staging.display()))?;
        let seq = SCRATCH_SEQ.fetch_add(1, Ordering::Relaxed);
        let scratch = staging.join(format!(".helper-{}-{seq}", std::process::id()));
        fs::create_dir_all(&scratch)
            .map_err(|err| format!("failed creating helper scratch dir: {err}"))?;
        let _guard = ScratchDirGuard(scratch.clone());
        let out_path = scratch.join("helper.json");

        let mut cmd = Command::new(&python);
        let _ = cmd
            .args(["-I", "-B", "-X", "utf8", "-m"])
            .arg(format!(
                "{}.desktop.permissions_helper",
                release_package(&release)
            ))
            .args(["converge", "--home"])
            .arg(&config.meiva_home)
            .arg("--host-home")
            .arg(&config.host_home)
            .arg("--out")
            .arg(&out_path)
            .current_dir(&release)
            .env("HOME", &config.user_home)
            .env("MEIVA_NODE_HOME", &config.host_home)
            .env("MEIVA_HOME", &config.meiva_home);

        if let Some(extra_path) = &config.extra_path {
            let _ = cmd.env("PATH", extra_path);
        } else if let Ok(path) = env::var("PATH") {
            let _ = cmd.env("PATH", path);
        }
        for (key, value) in &config.env {
            let _ = cmd.env(key, value);
        }

        let run = run_bounded(&mut cmd, self.timeout, MAX_OUTPUT_BYTES)?;
        parse_helper_status(&out_path, &run)
    }
}

impl PermissionsHelperConverger for LaunchdPermissionsHelperConverger {
    fn converge(&self, release_dir: &Path, config: &RootConfig) -> Result<(), String> {
        if !should_converge_permissions_helper(
            cfg!(target_os = "macos"),
            &config.agents_dir,
            &config.user_home,
        ) {
            return Ok(());
        }
        self.run_converge(release_dir, config)
    }
}

/// Atomically point `<user_home>/.local/bin/meiva` at `<current_link>/bin/meiva`.
pub fn point_path_entry(user_home: &Path, current_link: &Path) -> Result<PathBuf, String> {
    let link = user_home.join(".local").join("bin").join("meiva");
    let target = current_link.join("bin").join("meiva");
    atomic_symlink(&link, &target)
        .map_err(|err| format!("failed pointing {}: {err}", link.display()))?;
    Ok(link)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::os::unix::fs::PermissionsExt;

    fn test_config(root: &Path, agents_dir: PathBuf) -> RootConfig {
        RootConfig {
            node: "demo".to_owned(),
            host_home: root.join("host"),
            user_home: root.join("user"),
            meiva_home: root.join("meiva"),
            config_path: root.join("host/host.json"),
            agents_dir,
            local_port: 18281,
            browser_port: 8280,
            web_port: 8290,
            bind_host: "127.0.0.1".to_owned(),
            root_port: 18283,
            host_label: "meiva.host.demo".to_owned(),
            web_label: None,
            keep_releases: 2,
            min_free_mb: 128,
            python_bin: PathBuf::from("/opt/toolchain/bin/python3.12"),
            extra_path: None,
            env: BTreeMap::new(),
            meiva_harness_executable: None,
        }
    }

    fn write_exec(path: &Path, body: &str) {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).expect("mkdir");
        }
        let mut f = fs::File::create(path).expect("create");
        f.write_all(body.as_bytes()).expect("write");
        drop(f);
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).expect("chmod");
    }

    #[test]
    fn eligibility_gate_requires_macos_and_default_launch_agents_dir() {
        let id = SCRATCH_SEQ.fetch_add(1, Ordering::Relaxed);
        let root =
            std::env::temp_dir().join(format!("meiva-helper-gate-{}-{id}", std::process::id()));
        let user = root.join("user");
        let default_agents = user.join("Library/LaunchAgents");
        let other_agents = root.join("other-agents");
        fs::create_dir_all(&default_agents).expect("mkdir default");
        fs::create_dir_all(&other_agents).expect("mkdir other");

        assert!(should_converge_permissions_helper(
            true,
            &default_agents,
            &user
        ));
        assert!(!should_converge_permissions_helper(
            true,
            &other_agents,
            &user
        ));
        assert!(!should_converge_permissions_helper(
            false,
            &default_agents,
            &user
        ));

        // Non-default agents_dir skips subprocess even on macOS.
        let rel = root.join("rel");
        let marker = root.join("ran");
        write_exec(
            &rel.join(".venv/bin/python"),
            &format!("#!/bin/sh\ntouch '{}'\nexit 0\n", marker.display()),
        );
        let cfg = test_config(&root, other_agents);
        assert!(LaunchdPermissionsHelperConverger::default()
            .converge(&rel, &cfg)
            .is_ok());
        assert!(!marker.exists());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn helper_status_parses_only_out_file_and_handles_all_outcomes() {
        let id = SCRATCH_SEQ.fetch_add(1, Ordering::Relaxed);
        let root =
            std::env::temp_dir().join(format!("meiva-helper-status-{}-{id}", std::process::id()));
        fs::create_dir_all(&root).expect("mkdir");
        let out = root.join("helper.json");
        let finished = |ended, stdout: &[u8], stderr: &[u8]| Finished {
            ended,
            stdout: stdout.to_vec(),
            stderr: stderr.to_vec(),
        };

        for ok_status in HELPER_SUCCESS_STATUSES {
            fs::write(&out, format!(r#"{{"status":"{ok_status}"}}"#)).expect("write");
            assert!(
                parse_helper_status(
                    &out,
                    &finished(Ended::Exited(0), b"log line", b"warn: noisy")
                )
                .is_ok(),
                "{ok_status}"
            );
        }

        // Valid JSON on stdout must not be parsed when out_path is missing or invalid.
        let _ = fs::remove_file(&out);
        let err = parse_helper_status(
            &out,
            &finished(Ended::Exited(0), br#"{"status":"current"}"#, b""),
        )
        .expect_err("missing out file must fail");
        assert_eq!(err, "invalid helper response");

        fs::write(&out, b"not-json").expect("write");
        assert_eq!(
            parse_helper_status(&out, &finished(Ended::Exited(0), b"", b"")).expect_err("bad json"),
            "invalid helper response"
        );

        fs::write(&out, b"[]").expect("write");
        assert_eq!(
            parse_helper_status(&out, &finished(Ended::Exited(0), b"", b""))
                .expect_err("non-object"),
            "invalid helper response"
        );

        fs::write(&out, br#"{"status":"error","error":"codesign denied"}"#).expect("write");
        assert_eq!(
            parse_helper_status(&out, &finished(Ended::Exited(1), b"", b"ignored"))
                .expect_err("status error"),
            "codesign denied"
        );

        let _ = fs::remove_file(&out);
        assert_eq!(
            parse_helper_status(&out, &finished(Ended::Exited(2), b"", b"line1\nboom\n"))
                .expect_err("nonzero no file"),
            "exit=2: boom"
        );
        assert_eq!(
            parse_helper_status(&out, &finished(Ended::Exited(3), b"", b""))
                .expect_err("nonzero empty"),
            "exit=3: no output"
        );
        assert_eq!(
            parse_helper_status(
                &out,
                &finished(Ended::Exited(4), b"copying files", b"denied")
            )
            .expect_err("progress on stdout"),
            "exit=4: denied"
        );
        assert_eq!(
            parse_helper_status(&out, &finished(Ended::Signaled(9), b"", b"slow"))
                .expect_err("signal"),
            "was killed by signal 9 (stderr: slow)"
        );
        assert!(parse_helper_status(
            &out,
            &finished(Ended::TimedOut(Duration::from_secs(5)), b"", b"slow")
        )
        .expect_err("timeout")
        .contains("timed out"));

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn release_children_run_the_package_installed_in_the_release() {
        let id = SCRATCH_SEQ.fetch_add(1, Ordering::Relaxed);
        let root =
            std::env::temp_dir().join(format!("meiva-release-child-{}-{id}", std::process::id()));
        let cfg = test_config(&root, root.join("user/Library/LaunchAgents"));
        for package in ["meiva_meta_harness", "mmhr"] {
            let rel = root.join(package);
            fs::create_dir_all(rel.join(".venv/lib/python3.12/site-packages").join(package))
                .expect("mkdir");
            let log = root.join(format!("{package}.log"));
            write_exec(
                &rel.join(".venv/bin/python"),
                &format!("#!/bin/sh\necho \"$*\" >> '{}'\nexit 1\n", log.display()),
            );
            assert!(SubprocessUnitRenderer::default()
                .render(&rel, &cfg)
                .is_err());
            assert!(LaunchdPermissionsHelperConverger::default()
                .run_converge(&rel, &cfg)
                .is_err());
            let recorded = fs::read_to_string(&log).expect("read args");
            let calls: Vec<&str> = recorded.lines().collect();
            let flags = "-I -B -X utf8 -m";
            assert_eq!(calls.len(), 2);
            assert!(calls[0].starts_with(&format!(
                "{flags} {package}.deploy_tools host preflight --home "
            )));
            assert!(calls[1].starts_with(&format!(
                "{flags} {package}.desktop.permissions_helper converge --home "
            )));
        }
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn run_converge_invokes_release_python_with_exact_flags_and_cleans_scratch() {
        let id = SCRATCH_SEQ.fetch_add(1, Ordering::Relaxed);
        let root =
            std::env::temp_dir().join(format!("meiva-helper-exec-{}-{id}", std::process::id()));
        let rel = root.join("rel-1");
        let cfg = test_config(&root, root.join("user/Library/LaunchAgents"));
        let args_log = root.join("args.log");
        write_exec(
            &rel.join(".venv/bin/python"),
            &format!(
                "#!/bin/sh\nprintf '%s\\n' \"$@\" > '{}'\necho 'noisy warning' >&2\nout=''\nwhile [ $# -gt 0 ]; do\n  if [ \"$1\" = \"--out\" ]; then out=\"$2\"; shift 2; else shift; fi\ndone\nprintf '{{\"status\":\"rebuilt\",\"source_hash\":\"abc\",\"dr_preserved\":true}}' > \"$out\"\n",
                args_log.display()
            ),
        );
        let converger = LaunchdPermissionsHelperConverger::new(Duration::from_secs(5));
        assert!(converger.run_converge(&rel, &cfg).is_ok());

        let recorded = fs::read_to_string(&args_log).expect("read args");
        let args: Vec<&str> = recorded.lines().collect();
        assert_eq!(
            &args[..9],
            &[
                "-I",
                "-B",
                "-X",
                "utf8",
                "-m",
                "meiva_meta_harness.desktop.permissions_helper",
                "converge",
                "--home",
                &cfg.meiva_home.display().to_string(),
            ]
        );
        assert_eq!(args[9], "--host-home");
        assert_eq!(args[10], cfg.host_home.display().to_string());
        assert_eq!(args[11], "--out");
        let staging = HostLayout::new(cfg.host_home.clone()).deploy_staging_dir();
        let entries: Vec<_> = fs::read_dir(&staging)
            .expect("read staging")
            .filter_map(Result::ok)
            .collect();
        assert!(entries.is_empty(), "scratch dir leaked: {entries:?}");

        let _ = fs::remove_dir_all(&root);
    }
}
