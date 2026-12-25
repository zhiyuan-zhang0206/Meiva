//! Zero-overhead `exec` passthrough to the release's Python `meiva` CLI.
//!
//! Resolves the target in order:
//! 1. `MEIVA_PYTHON_CLI` environment variable (must be an existing executable file path).
//! 2. Sibling `<release>/.venv/bin/python -P -m meiva_meta_harness.cli`, found by walking
//!    `argv[0]` (resolved via `PATH` or `cwd`) and `current_exe()` **hop-by-hop** across symlinks
//!    rather than jumping directly via `canonicalize()`. That ensures a double symlink such as
//!    `<release>/bin/meiva -> ../rust-bin/meiva -> ../../shared/rust-builds/<hash>/bin/meiva`
//!    resolves `<release>/.venv/bin/python` instead of the shared build pool directory.

use std::collections::{BTreeMap, HashSet};
use std::ffi::OsString;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::Command;

pub const PYTHON_CLI_ENV: &str = "MEIVA_PYTHON_CLI";
const MAX_SYMLINK_HOPS: usize = 16;

#[derive(Debug, PartialEq, Eq)]
pub struct PassthroughTarget {
    pub program: PathBuf,
    pub prefix_args: Vec<OsString>,
}

fn is_executable_file(path: &Path) -> bool {
    fs::metadata(path).is_ok_and(|meta| meta.is_file() && (meta.permissions().mode() & 0o111 != 0))
}

fn resolve_argv0(argv0: &Path, env: &BTreeMap<String, String>) -> Option<PathBuf> {
    if argv0.as_os_str().is_empty() {
        return None;
    }
    if argv0.is_absolute() {
        return Some(argv0.to_path_buf());
    }
    if argv0.components().count() > 1 {
        return std::env::current_dir().ok().map(|cwd| cwd.join(argv0));
    }
    let path_var = env.get("PATH")?;
    for dir in std::env::split_paths(path_var) {
        if dir.as_os_str().is_empty() {
            continue;
        }
        let candidate = dir.join(argv0);
        if is_executable_file(&candidate) {
            return Some(candidate);
        }
    }
    None
}

fn venv_python_near(link_or_file: &Path) -> Option<PathBuf> {
    let dir = link_or_file.parent()?;
    let mut candidates = Vec::with_capacity(2);
    if dir.components().next_back() == Some(Component::ParentDir) {
        candidates.push(dir.join("..").join(".venv").join("bin").join("python"));
    } else if let Some(release_dir) = dir.parent() {
        candidates.push(release_dir.join(".venv").join("bin").join("python"));
    }
    candidates.push(dir.join(".venv").join("bin").join("python"));
    candidates.into_iter().find(|p| is_executable_file(p))
}

fn walk_symlinks_for_venv(start: &Path) -> Option<PathBuf> {
    let mut current = start.to_path_buf();
    let mut visited = HashSet::new();
    for _ in 0..=MAX_SYMLINK_HOPS {
        if !visited.insert(current.clone()) {
            return None;
        }
        if let Some(python) = venv_python_near(&current) {
            return Some(python);
        }
        let meta = fs::symlink_metadata(&current).ok()?;
        if !meta.file_type().is_symlink() {
            return None;
        }
        let target = fs::read_link(&current).ok()?;
        current = if target.is_absolute() {
            target
        } else {
            current.parent()?.join(target)
        };
    }
    None
}

fn python_prefix_args() -> Vec<OsString> {
    vec![
        OsString::from("-P"),
        OsString::from("-m"),
        OsString::from("meiva_meta_harness.cli"),
    ]
}

pub fn resolve_passthrough_target(
    exe_path: &Path,
    argv0: Option<&Path>,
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

    let mut roots = Vec::with_capacity(2);
    if let Some(raw_argv0) = argv0 {
        if let Some(resolved) = resolve_argv0(raw_argv0, env) {
            roots.push(resolved);
        }
    }
    roots.push(exe_path.to_path_buf());

    for root in roots {
        if let Some(python) = walk_symlinks_for_venv(&root) {
            return Ok(PassthroughTarget {
                program: python,
                prefix_args: python_prefix_args(),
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
    argv0: Option<&Path>,
    orig_args: &[OsString],
    env: &BTreeMap<String, String>,
) -> String {
    let target = match resolve_passthrough_target(exe_path, argv0, env) {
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
        let resolved = resolve_passthrough_target(&self_bin, None, &env).unwrap();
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
        assert!(resolve_passthrough_target(&self_bin, None, &env)
            .unwrap_err()
            .contains("same meiva binary"));

        env.insert(
            PYTHON_CLI_ENV.to_string(),
            dir.join("missing").to_string_lossy().to_string(),
        );
        assert!(resolve_passthrough_target(&self_bin, None, &env)
            .unwrap_err()
            .contains("not executable"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn walks_double_symlink_and_finds_release_venv_before_shared_pool() {
        let dir = temp_dir("double-link");
        let host = dir.join("host");
        let pool_bin = host.join("shared/rust-builds/abc123/bin/meiva");
        let decoy_venv = host.join("shared/rust-builds/abc123/.venv/bin/python");
        let release = host.join("releases/rel-1");
        let release_rust_link = release.join("rust-bin/meiva");
        let release_bin_link = release.join("bin/meiva");
        let release_venv = release.join(".venv/bin/python");
        let user_bin_dir = dir.join("local-bin");
        let user_link = user_bin_dir.join("meiva");

        touch_exec(&pool_bin);
        touch_exec(&decoy_venv);
        touch_exec(&release_venv);
        fs::create_dir_all(release_rust_link.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(
            "../../../shared/rust-builds/abc123/bin/meiva",
            &release_rust_link,
        )
        .unwrap();
        fs::create_dir_all(release_bin_link.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink("../rust-bin/meiva", &release_bin_link).unwrap();
        std::os::unix::fs::symlink(&release, host.join("current")).unwrap();
        fs::create_dir_all(&user_bin_dir).unwrap();
        std::os::unix::fs::symlink(host.join("current/bin/meiva"), &user_link).unwrap();

        let mut env = BTreeMap::new();
        env.insert(
            "PATH".to_string(),
            user_bin_dir.to_string_lossy().to_string(),
        );
        // Simulate Linux /proc/self/exe returning the fully resolved shared-pool target while
        // argv[0] is bare `meiva` on PATH.
        let resolved =
            resolve_passthrough_target(&pool_bin, Some(Path::new("meiva")), &env).unwrap();
        assert_eq!(
            fs::canonicalize(&resolved.program).unwrap(),
            fs::canonicalize(&release_venv).unwrap()
        );
        assert_eq!(resolved.prefix_args, python_prefix_args());

        // Also works when invoked directly through `<release>/bin/meiva`.
        let direct =
            resolve_passthrough_target(&pool_bin, Some(&release_bin_link), &BTreeMap::new())
                .unwrap();
        assert_eq!(
            fs::canonicalize(&direct.program).unwrap(),
            fs::canonicalize(&release_venv).unwrap()
        );

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn symlink_loops_deep_chains_and_dangling_links_terminate_boundedly() {
        let dir = temp_dir("symlink-edges");
        // Cycle: a -> b -> a
        let a = dir.join("a");
        let b = dir.join("b");
        std::os::unix::fs::symlink(&b, &a).unwrap();
        std::os::unix::fs::symlink(&a, &b).unwrap();
        assert!(walk_symlinks_for_venv(&a).is_none());

        // Self-loop: self -> self
        let self_link = dir.join("self");
        std::os::unix::fs::symlink(&self_link, &self_link).unwrap();
        assert!(walk_symlinks_for_venv(&self_link).is_none());

        // Dangling symlink
        let dangling = dir.join("dangling");
        std::os::unix::fs::symlink(dir.join("missing/target"), &dangling).unwrap();
        assert!(walk_symlinks_for_venv(&dangling).is_none());

        // Deep chain (> MAX_SYMLINK_HOPS) leading to a valid venv at the end.
        let end_dir = dir.join("end");
        let end_bin = end_dir.join("bin/meiva");
        let end_venv = end_dir.join(".venv/bin/python");
        touch_exec(&end_bin);
        touch_exec(&end_venv);
        let mut prev = end_bin;
        for i in 0..(MAX_SYMLINK_HOPS + 4) {
            let link = dir.join(format!("hop-{i}"));
            std::os::unix::fs::symlink(&prev, &link).unwrap();
            prev = link;
        }
        assert!(walk_symlinks_for_venv(&prev).is_none());

        // Relative symlink containing `..` where final file sits directly inside release dir.
        let rel = dir.join("rel");
        let sub = rel.join("sub");
        fs::create_dir_all(&sub).unwrap();
        let py = dir.join(".venv/bin/python");
        touch_exec(&py);
        let real_bin = rel.join("meiva");
        touch_exec(&real_bin);
        let sub_link = sub.join("meiva");
        std::os::unix::fs::symlink("../meiva", &sub_link).unwrap();
        assert_eq!(
            fs::canonicalize(walk_symlinks_for_venv(&sub_link).unwrap()).unwrap(),
            fs::canonicalize(&py).unwrap()
        );

        let _ = fs::remove_dir_all(&dir);
    }
}
