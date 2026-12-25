//! Zero-overhead `exec` passthrough to the release's Python `meiva` CLI.
//!
//! Resolves the target in order:
//! 1. `MEIVA_PYTHON_CLI` environment variable (must be an existing executable file path).
//! 2. Sibling `<release>/.venv/bin/python -m meiva_meta_harness.cli` relative to the
//!    canonicalized executable path (`<release>/bin/meiva` or `<release>/meiva`).

use std::collections::BTreeMap;
use std::ffi::OsString;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;

pub const PYTHON_CLI_ENV: &str = "MEIVA_PYTHON_CLI";

#[derive(Debug, PartialEq, Eq)]
pub struct PassthroughTarget {
    pub program: PathBuf,
    pub prefix_args: Vec<OsString>,
}

fn is_executable_file(path: &Path) -> bool {
    fs::metadata(path).is_ok_and(|meta| meta.is_file() && (meta.permissions().mode() & 0o111 != 0))
}

fn sibling_python_candidates(exe_path: &Path) -> Vec<PathBuf> {
    let resolved = fs::canonicalize(exe_path).unwrap_or_else(|_| exe_path.to_path_buf());
    let mut candidates = Vec::with_capacity(2);
    if let Some(exe_dir) = resolved.parent() {
        if let Some(release_dir) = exe_dir.parent() {
            candidates.push(release_dir.join(".venv").join("bin").join("python"));
        }
        candidates.push(exe_dir.join(".venv").join("bin").join("python"));
    }
    candidates
}

pub fn resolve_passthrough_target(
    exe_path: &Path,
    env: &BTreeMap<String, String>,
) -> Result<PassthroughTarget, String> {
    let self_canonical = fs::canonicalize(exe_path).ok();
    if let Some(raw) = env.get(PYTHON_CLI_ENV).filter(|s| !s.trim().is_empty()) {
        let candidate = PathBuf::from(raw);
        if !is_executable_file(&candidate) {
            return Err(format!(
                "{PYTHON_CLI_ENV} does not exist or is not executable: {}",
                candidate.display()
            ));
        }
        if let (Some(me), Ok(target)) = (&self_canonical, fs::canonicalize(&candidate)) {
            if me == &target {
                return Err(format!(
                    "{PYTHON_CLI_ENV} points to this same meiva binary: {}",
                    candidate.display()
                ));
            }
        }
        return Ok(PassthroughTarget {
            program: candidate,
            prefix_args: Vec::new(),
        });
    }

    for python in sibling_python_candidates(exe_path) {
        if is_executable_file(&python) {
            return Ok(PassthroughTarget {
                program: python,
                prefix_args: vec![
                    OsString::from("-m"),
                    OsString::from("meiva_meta_harness.cli"),
                ],
            });
        }
    }

    Err(format!(
        "cannot locate Python CLI fallback: set {PYTHON_CLI_ENV} or install .venv/bin/python beside this release"
    ))
}

/// Replace the current process image with the Python CLI, preserving `argv[1..]`,
/// stdio descriptors, environment, exit code, and signals.
pub fn exec_passthrough(
    exe_path: &Path,
    orig_args: &[String],
    env: &BTreeMap<String, String>,
) -> String {
    let target = match resolve_passthrough_target(exe_path, env) {
        Ok(t) => t,
        Err(err) => return err,
    };
    let err = Command::new(&target.program)
        .args(&target.prefix_args)
        .args(orig_args)
        .exec();
    format!("failed to exec {}: {err}", target.program.display())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("meiva-pt-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn touch_exec(path: &Path) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
    }

    #[test]
    fn env_override_wins_and_rejects_self_or_missing() {
        let dir = temp_dir("env");
        let self_bin = dir.join("bin/meiva");
        let mock = dir.join("mock-cli");
        touch_exec(&self_bin);
        touch_exec(&mock);

        let mut env = BTreeMap::new();
        env.insert(
            PYTHON_CLI_ENV.to_string(),
            mock.to_string_lossy().to_string(),
        );
        let resolved = resolve_passthrough_target(&self_bin, &env).unwrap();
        assert_eq!(
            resolved,
            PassthroughTarget {
                program: mock,
                prefix_args: Vec::new(),
            }
        );

        env.insert(
            PYTHON_CLI_ENV.to_string(),
            self_bin.to_string_lossy().to_string(),
        );
        assert!(resolve_passthrough_target(&self_bin, &env)
            .unwrap_err()
            .contains("same meiva binary"));

        env.insert(
            PYTHON_CLI_ENV.to_string(),
            dir.join("missing").to_string_lossy().to_string(),
        );
        assert!(resolve_passthrough_target(&self_bin, &env)
            .unwrap_err()
            .contains("not executable"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn discovers_sibling_release_venv_python_even_through_symlink() {
        let dir = temp_dir("venv");
        let release = dir.join("release");
        let real_bin = release.join("bin/meiva");
        let venv_python = release.join(".venv/bin/python");
        let symlink_bin = dir.join("link/meiva");
        touch_exec(&real_bin);
        touch_exec(&venv_python);
        fs::create_dir_all(symlink_bin.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&real_bin, &symlink_bin).unwrap();

        let env = BTreeMap::new();
        let resolved = resolve_passthrough_target(&symlink_bin, &env).unwrap();
        assert_eq!(
            resolved,
            PassthroughTarget {
                program: fs::canonicalize(&venv_python).unwrap(),
                prefix_args: vec![
                    OsString::from("-m"),
                    OsString::from("meiva_meta_harness.cli"),
                ],
            }
        );

        let _ = fs::remove_dir_all(&dir);
    }
}
