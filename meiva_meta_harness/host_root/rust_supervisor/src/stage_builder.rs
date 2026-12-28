//! Pluggable stage builders delegating Python/Node artifact builds to single-source Python code.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use serde::{Deserialize, Serialize};

use crate::config::RootConfig;
use crate::fs_ops::{round_ms, HostLayout};
use crate::plist::discover_bridges;
use crate::release_package::release_package;
use crate::subprocess::{format_failure_detail, run_bounded, Ended, MAX_OUTPUT_BYTES};

/// Matches `DEPLOY_UV_PNPM_TIMEOUT_S` in `base/host/env/process_lifecycle.py`.
pub const DEFAULT_STAGE_TIMEOUT: Duration = Duration::from_secs(1800);

/// Invokes the single-source Python stage and prune steps once and exits, freeing Python RSS.
/// `{package}` stands for the package of the release whose interpreter runs it.
const PYTHON_STAGE_ENTRYPOINT: &str = "\
import dataclasses, json, sys, time
from pathlib import Path
from {package}.host_deploy import HostLayout, default_run_subprocess, elapsed_seconds
from {package}.host_root.config import load_root_config
from {package}.host_root.staging import default_stage_steps, run_default_prune_steps

source_root, release_id, sha, host_home, user_home, agents_dir, bridges_flag, keep_staging_json = sys.argv[1:9]
config = load_root_config(Path(host_home), user_home=Path(user_home))
config = dataclasses.replace(config, agents_dir=Path(agents_dir))
layout = HostLayout(config.host_home)
keep_staging = json.loads(keep_staging_json)
steps = default_stage_steps()
src = Path(source_root)
_ = steps.stage_harness(src, sha, config, default_run_subprocess)
steps.stage_web_pools(src, config, default_run_subprocess)
_ = steps.stage_rust_pools(src, config, default_run_subprocess)
_ = steps.stage_host(src, release_id, sha, config, default_run_subprocess)
bridges = (
    list(steps.stage_bridges(src, release_id, sha, config, default_run_subprocess))
    if bridges_flag == 'true'
    else []
)
t_prune = time.monotonic()
try:
    prune = run_default_prune_steps(
        config=config,
        layout=layout,
        release_id=release_id,
        sha=sha,
        keep_staging=keep_staging,
    ).to_json()
except Exception as exc:
    prune = {'status': 'failed', 'removed': {}, 'errors': {'prune': str(exc)}}
prune_s = elapsed_seconds(t_prune, time.monotonic())
sys.stdout.write(json.dumps({'staged_bridges': bridges, 'prune': prune, 'prune_s': prune_s}) + '\\n')
";

/// Serializable summary matching `StagePruneSummary.to_json()` in `host_root/staging.py`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StagePruneSummary {
    pub status: String,
    pub removed: BTreeMap<String, Vec<String>>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub errors: BTreeMap<String, String>,
}

/// Result of staging a source tree across all units, plus online prune results when run.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct StageBuildResult {
    pub staged_bridges: Vec<String>,
    pub prune: Option<StagePruneSummary>,
    pub prune_s: Option<f64>,
}

/// Stage builder responsible for turning an extracted source tree into a runnable release.
pub trait StageBuilder: Send + Sync {
    fn build(
        &self,
        source_root: &Path,
        release_id: &str,
        sha: &str,
        include_bridges: bool,
        keep_staging: &[String],
        config: &RootConfig,
    ) -> Result<StageBuildResult, String>;
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StageBuilderOutput {
    staged_bridges: Vec<String>,
    prune: StagePruneSummary,
    prune_s: f64,
}

/// One-shot subprocess builder delegating `.venv`, web pool, and `host_units` builds to Python.
///
/// Avoids duplicating `uv`/`pnpm`/`host_units` build logic in Rust while keeping the resident
/// supervisor free of Python runtime memory between stage requests.
#[derive(Debug, Clone)]
pub struct SubprocessStageBuilder {
    command_override: Option<PathBuf>,
    bootstrap_python: Option<PathBuf>,
    timeout: Duration,
}

impl Default for SubprocessStageBuilder {
    fn default() -> Self {
        Self::new(None, DEFAULT_STAGE_TIMEOUT)
    }
}

impl SubprocessStageBuilder {
    pub fn new(command_override: Option<PathBuf>, timeout: Duration) -> Self {
        Self {
            command_override,
            bootstrap_python: None,
            timeout,
        }
    }

    /// Use the installer's Python environment until the first release provides its own.
    pub fn with_bootstrap_python(mut self, python: Option<PathBuf>) -> Self {
        self.bootstrap_python = python;
        self
    }

    fn resolve_program(&self, config: &RootConfig) -> (PathBuf, Vec<String>) {
        if let Some(cmd) = &self.command_override {
            return (cmd.clone(), Vec::new());
        }
        let current = HostLayout::new(config.host_home.clone()).current_link();
        let current_venv_python = current.join(".venv").join("bin").join("python");
        let (python, package) = if current_venv_python.is_file() {
            (current_venv_python, release_package(&current))
        } else {
            let python = self.bootstrap_python.as_ref().unwrap_or(&config.python_bin);
            // Preserve the venv path even when its interpreter is a symlink to the toolchain.
            let release = python.ancestors().nth(3).unwrap_or(&current);
            (python.clone(), release_package(release))
        };
        (
            python,
            vec![
                "-I".to_owned(),
                "-B".to_owned(),
                "-c".to_owned(),
                PYTHON_STAGE_ENTRYPOINT.replace("{package}", package),
            ],
        )
    }
}

fn parse_stage_output(stdout: &[u8]) -> Result<StageBuildResult, String> {
    let text = String::from_utf8_lossy(stdout);
    let last_line = text
        .lines()
        .rev()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .ok_or_else(|| "stage subprocess exited 0 without JSON output on stdout".to_owned())?;
    let parsed: StageBuilderOutput = serde_json::from_str(last_line)
        .map_err(|err| format!("stage subprocess returned invalid JSON output: {err}"))?;
    if !parsed.prune_s.is_finite() || parsed.prune_s < 0.0 {
        return Err(format!(
            "stage subprocess returned invalid prune_s: {}",
            parsed.prune_s
        ));
    }
    Ok(StageBuildResult {
        staged_bridges: parsed.staged_bridges,
        prune: Some(parsed.prune),
        prune_s: Some(round_ms(parsed.prune_s)),
    })
}

impl StageBuilder for SubprocessStageBuilder {
    fn build(
        &self,
        source_root: &Path,
        release_id: &str,
        sha: &str,
        include_bridges: bool,
        keep_staging: &[String],
        config: &RootConfig,
    ) -> Result<StageBuildResult, String> {
        let (program, prefix_args) = self.resolve_program(config);
        let keep_staging_json = serde_json::to_string(keep_staging)
            .map_err(|err| format!("failed serializing keep_staging: {err}"))?;
        let mut cmd = Command::new(&program);
        let _ = cmd
            .args(&prefix_args)
            .arg(source_root)
            .arg(release_id)
            .arg(sha)
            .arg(&config.host_home)
            .arg(&config.user_home)
            .arg(&config.agents_dir)
            .arg(if include_bridges { "true" } else { "false" })
            .arg(&keep_staging_json);

        let run = run_bounded(&mut cmd, self.timeout, MAX_OUTPUT_BYTES)?;
        match run.ended {
            Ended::Exited(0) => parse_stage_output(&run.stdout),
            ended => Err(format!(
                "stage subprocess {ended} ({})",
                format_failure_detail(&run.stdout, &run.stderr)
            )),
        }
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
        _keep_staging: &[String],
        config: &RootConfig,
    ) -> Result<StageBuildResult, String> {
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
        Ok(StageBuildResult {
            staged_bridges: bridges,
            prune: None,
            prune_s: None,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::os::unix::fs::PermissionsExt;
    use std::sync::atomic::{AtomicU64, Ordering};

    static SEQ: AtomicU64 = AtomicU64::new(0);

    fn temp_dir(name: &str) -> PathBuf {
        let id = SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "meiva-stage-builder-{name}-{}-{id}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("mkdir");
        dir
    }

    fn write_script(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        let mut f = fs::File::create(&path).expect("create script");
        f.write_all(body.as_bytes()).expect("write script");
        drop(f);
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).expect("chmod");
        path
    }

    fn test_config(root: &Path) -> RootConfig {
        RootConfig {
            node: "demo".to_owned(),
            host_home: root.join("host"),
            user_home: root.join("user"),
            meiva_home: root.join("meiva"),
            config_path: root.join("host/host.json"),
            agents_dir: root.join("agents"),
            local_port: 18281,
            browser_port: 8280,
            web_port: 8290,
            bind_host: "127.0.0.1".to_owned(),
            root_port: 18283,
            host_label: "meiva.host.demo".to_owned(),
            web_label: None,
            keep_releases: 2,
            min_free_mb: 128,
            python_bin: PathBuf::from("/opt/toolchain/bin/interpreter"),
            extra_path: None,
            env: BTreeMap::new(),
            meiva_harness_executable: None,
        }
    }

    #[test]
    fn subprocess_stage_builder_parses_json_and_passes_args() {
        let dir = temp_dir("ok");
        let script = write_script(
            &dir,
            "stage-ok.sh",
            "#!/bin/sh\nprintf 'progress line\\n'\nprintf '{\"staged_bridges\":[\"%s:%s\"],\"prune\":{\"status\":\"ok\",\"removed\":{\"releases\":[\"old\"]}},\"prune_s\":0.1254}\\n' \"$2\" \"$7\"\nprintf '%s' \"$8\" > \"$1/keep.json\"\n",
        );
        let cfg = test_config(&dir);
        let keep = vec!["upload-1.tar.gz".to_owned(), "root-stage-rel-1".to_owned()];
        let builder = SubprocessStageBuilder::new(Some(script), Duration::from_secs(5));
        let out = builder
            .build(&dir, "rel-1", "a".repeat(40).as_str(), true, &keep, &cfg)
            .expect("stage ok");
        assert_eq!(out.staged_bridges, vec!["rel-1:true"]);
        assert_eq!(out.prune_s, Some(0.125));
        let prune = out.prune.expect("prune summary");
        assert_eq!(prune.status, "ok");
        assert_eq!(prune.removed.get("releases"), Some(&vec!["old".to_owned()]));
        assert!(prune.errors.is_empty());
        let saved_keep: Vec<String> =
            serde_json::from_str(&fs::read_to_string(dir.join("keep.json")).expect("read keep"))
                .expect("json");
        assert_eq!(saved_keep, keep);
        assert!(PYTHON_STAGE_ENTRYPOINT.contains("steps.stage_rust_pools("));
        assert!(PYTHON_STAGE_ENTRYPOINT.contains("run_default_prune_steps("));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn first_stage_uses_bootstrap_python_until_current_has_its_own() {
        let dir = temp_dir("first-stage");
        let cfg = test_config(&dir);
        let current = HostLayout::new(cfg.host_home.clone()).current_link();
        assert!(!current.exists());
        let bootstrap = write_script(
            &dir,
            "bootstrap-python",
            "#!/bin/sh\ntest \"$1 $2 $3\" = '-I -B -c' && test \"$6\" = rel-first || exit 2\nprintf '%s\n' '{\"staged_bridges\":[],\"prune\":{\"status\":\"ok\",\"removed\":{}},\"prune_s\":0}'\n",
        );
        let builder = SubprocessStageBuilder::default().with_bootstrap_python(Some(bootstrap));
        let result = builder
            .build(&dir, "rel-first", &"a".repeat(40), false, &[], &cfg)
            .expect("stage with no current release");
        assert_eq!(result.prune.expect("prune result").status, "ok");

        let bin = current.join(".venv/bin");
        fs::create_dir_all(&bin).expect("create current venv bin");
        let selected = write_script(&bin, "python", "#!/bin/sh\n");
        assert_eq!(builder.resolve_program(&cfg).0, selected);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn stage_entrypoint_imports_the_package_of_the_release_that_runs_it() {
        for package in ["meiva_meta_harness", "mmhr"] {
            let dir = temp_dir(package);
            let cfg = test_config(&dir);
            let venv = cfg.host_home.join("current/.venv");
            fs::create_dir_all(venv.join("bin")).expect("mkdir");
            fs::create_dir_all(venv.join("lib/python3.12/site-packages").join(package))
                .expect("mkdir");
            let python = write_script(&venv.join("bin"), "python", "#!/bin/sh\n");

            let (program, args) = SubprocessStageBuilder::default().resolve_program(&cfg);

            assert_eq!(program, python);
            let script = args.last().expect("script");
            assert!(!script.contains("{package}"));
            for module in ["host_deploy", "host_root.config", "host_root.staging"] {
                assert!(
                    script.contains(&format!("\nfrom {package}.{module} import ")),
                    "{script}"
                );
            }
            let _ = fs::remove_dir_all(&dir);
        }
    }

    #[test]
    fn subprocess_stage_builder_reports_nonzero_timeout_bad_json_and_missing_bin() {
        let dir = temp_dir("err");
        let cfg = test_config(&dir);
        let sha = "a".repeat(40);
        let keep: Vec<String> = Vec::new();

        let fail_script = write_script(&dir, "fail.sh", "#!/bin/sh\necho boom >&2\nexit 7\n");
        let err = SubprocessStageBuilder::new(Some(fail_script), Duration::from_secs(5))
            .build(&dir, "rel-1", &sha, false, &keep, &cfg)
            .expect_err("nonzero must fail");
        assert!(err.contains("exit code 7") && err.contains("boom"), "{err}");

        let slow_script = write_script(&dir, "slow.sh", "#!/bin/sh\nsleep 10\n");
        let err = SubprocessStageBuilder::new(Some(slow_script), Duration::from_millis(120))
            .build(&dir, "rel-1", &sha, false, &keep, &cfg)
            .expect_err("timeout must fail");
        assert!(err.contains("timed out"), "{err}");

        let bad_json = write_script(&dir, "bad.sh", "#!/bin/sh\necho not-json\n");
        let err = SubprocessStageBuilder::new(Some(bad_json), Duration::from_secs(5))
            .build(&dir, "rel-1", &sha, false, &keep, &cfg)
            .expect_err("bad json must fail");
        assert!(err.contains("invalid JSON"), "{err}");

        let missing_prune = write_script(
            &dir,
            "missing-prune.sh",
            "#!/bin/sh\nprintf '{\"staged_bridges\":[]}\\n'\n",
        );
        let err = SubprocessStageBuilder::new(Some(missing_prune), Duration::from_secs(5))
            .build(&dir, "rel-1", &sha, false, &keep, &cfg)
            .expect_err("missing prune must fail");
        assert!(err.contains("invalid JSON"), "{err}");

        let neg_prune_s = write_script(
            &dir,
            "neg-prune.sh",
            "#!/bin/sh\nprintf '{\"staged_bridges\":[],\"prune\":{\"status\":\"ok\",\"removed\":{}},\"prune_s\":-0.5}\\n'\n",
        );
        let err = SubprocessStageBuilder::new(Some(neg_prune_s), Duration::from_secs(5))
            .build(&dir, "rel-1", &sha, false, &keep, &cfg)
            .expect_err("negative prune_s must fail");
        assert!(err.contains("invalid prune_s"), "{err}");

        let failed_prune = write_script(
            &dir,
            "failed-prune.sh",
            "#!/bin/sh\nprintf '{\"staged_bridges\":[],\"prune\":{\"status\":\"failed\",\"removed\":{\"releases\":[\"old\"]},\"errors\":{\"harness\":\"denied\"}},\"prune_s\":0.2}\\n'\n",
        );
        let out = SubprocessStageBuilder::new(Some(failed_prune), Duration::from_secs(5))
            .build(&dir, "rel-1", &sha, false, &keep, &cfg)
            .expect("prune error must stay fail-soft");
        let prune = out.prune.expect("prune summary");
        assert_eq!(prune.status, "failed");
        assert_eq!(prune.errors.get("harness"), Some(&"denied".to_owned()));

        let missing = dir.join("does-not-exist");
        let err = SubprocessStageBuilder::new(Some(missing), Duration::from_secs(5))
            .build(&dir, "rel-1", &sha, false, &keep, &cfg)
            .expect_err("missing bin must fail");
        assert!(err.contains("failed spawning"), "{err}");

        let noisy = write_script(
            &dir,
            "noisy.sh",
            "#!/bin/sh\ni=0; while [ $i -lt 500 ]; do printf 'xxxxxxxxxx' >&2; i=$((i+1)); done\nexit 3\n",
        );
        let err = SubprocessStageBuilder::new(Some(noisy), Duration::from_secs(5))
            .build(&dir, "rel-1", &sha, false, &keep, &cfg)
            .expect_err("noisy nonzero must fail");
        assert!(err.contains("exit code 3") && err.contains("..."), "{err}");

        let _ = fs::remove_dir_all(&dir);
    }
}
