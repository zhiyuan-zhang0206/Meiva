//! Release unit rendering (`host preflight`), validation, launcher install, and replacement cleanup.

use std::collections::{BTreeMap, HashSet};
use std::env;
use std::fs;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::Duration;

use plist::Value as PlistValue;
use serde::Deserialize;

use crate::config::{reload_root_config, RootConfig};
use crate::fs_ops::{atomic_symlink, write_bytes_atomic, HostLayout};
use crate::plist::{find_installed, parse_plist_dict, service_kind, InstalledServices};
use crate::stage_builder::{
    format_failure_detail, read_bounded_stream, spawn_with_etxtbsy_retry, wait_with_timeout,
};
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

/// One rendered service definition from `python -m meiva_meta_harness.deploy_tools host preflight`.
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

/// Production renderer invoking `<release>/.venv/bin/python -m meiva_meta_harness.deploy_tools host preflight`.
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
            .args([
                "-I",
                "-B",
                "-X",
                "utf8",
                "-m",
                "meiva_meta_harness.deploy_tools",
            ])
            .args(["host", "preflight", "--home"])
            .arg(&config.host_home)
            .arg("--out")
            .arg(&out_path)
            .current_dir(&release)
            .env("HOME", &config.user_home)
            .env("MEIVA_NODE_HOME", &config.host_home)
            .env("MEIVA_HOME", &preflight_meiva_home)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0);

        if let Some(extra_path) = &config.extra_path {
            let _ = cmd.env("PATH", extra_path);
        } else if let Ok(path) = env::var("PATH") {
            let _ = cmd.env("PATH", path);
        }
        for (key, value) in &config.env {
            let _ = cmd.env(key, value);
        }

        let mut child = spawn_with_etxtbsy_retry(&mut cmd, &python)?;
        let stdout_pipe = child.stdout.take();
        let stderr_pipe = child.stderr.take();
        let stdout_reader =
            thread::spawn(move || stdout_pipe.map_or_else(Vec::new, read_bounded_stream));
        let stderr_reader =
            thread::spawn(move || stderr_pipe.map_or_else(Vec::new, read_bounded_stream));

        let exit_code = wait_with_timeout(&mut child, self.timeout)?;
        let stdout = stdout_reader.join().unwrap_or_default();
        let stderr = stderr_reader.join().unwrap_or_default();

        match exit_code {
            None => {
                return Err(format!(
                    "host preflight timed out after {:.1}s ({})",
                    self.timeout.as_secs_f64(),
                    format_failure_detail(&stdout, &stderr)
                ));
            }
            Some(0) => {}
            Some(code) => {
                let detail = String::from_utf8_lossy(&stderr);
                let out_text = String::from_utf8_lossy(&stdout);
                let last_line = detail
                    .lines()
                    .chain(out_text.lines())
                    .rev()
                    .map(str::trim)
                    .find(|l| !l.is_empty())
                    .map_or_else(|| format!("exit={code}"), str::to_owned);
                return Err(format!("host preflight failed: {last_line}"));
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

/// Atomically point `<user_home>/.local/bin/meiva` at `<current_link>/bin/meiva`.
pub fn point_path_entry(user_home: &Path, current_link: &Path) -> Result<PathBuf, String> {
    let link = user_home.join(".local").join("bin").join("meiva");
    let target = current_link.join("bin").join("meiva");
    atomic_symlink(&link, &target)
        .map_err(|err| format!("failed pointing {}: {err}", link.display()))?;
    Ok(link)
}
