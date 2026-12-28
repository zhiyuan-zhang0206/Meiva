//! Integration tests proving `meiva` transparently `exec`s into the Python CLI fallback
//! for cold commands, `--help`, and unrecognized flags while preserving argv, stdio, and exit codes.

use std::ffi::OsString;
use std::fs;
use std::io::Write;
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::{Mutex, MutexGuard, PoisonError};

/// These tests run one at a time. Each writes executables, and a child that another test starts
/// meanwhile would inherit the open file: Linux then refuses to run it ("Text file busy").
fn one_at_a_time() -> MutexGuard<'static, ()> {
    static RUNNING: Mutex<()> = Mutex::new(());
    RUNNING.lock().unwrap_or_else(PoisonError::into_inner)
}

fn meiva_bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_meiva"))
}

fn write_mock_script(dir: &std::path::Path, name: &str, body: &str) -> PathBuf {
    let path = dir.join(name);
    fs::write(&path, body).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
    path
}

fn temp_dir(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("meiva-cli-int-{}-{name}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    dir
}

#[test]
fn exec_passthrough_preserves_argv_stdio_and_exit_code() {
    let _one = one_at_a_time();
    let dir = temp_dir("passthrough");
    let mock = write_mock_script(
        &dir,
        "mock-python-cli.py",
        r#"#!/usr/bin/env python3
import json, sys
stdin_data = sys.stdin.read()
sys.stdout.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin_data}))
sys.stderr.write("mock-stderr-line\n")
sys.exit(42)
"#,
    );

    for argv in [
        vec!["fleet", "status", "--hosts", "a,b"],
        vec!["agents", "ls", "--unknown-flag", "hello world"],
        vec!["--help"],
        vec!["agents", "label", "7", "café --flag"],
    ] {
        let mut child = Command::new(meiva_bin())
            .args(&argv)
            .env("MEIVA_PYTHON_CLI", &mock)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(b"piped-input\n")
            .unwrap();
        let output = child.wait_with_output().unwrap();
        assert_eq!(output.status.code(), Some(42), "argv={argv:?}");
        assert_eq!(
            String::from_utf8_lossy(&output.stderr),
            "mock-stderr-line\n"
        );
        let parsed: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(parsed["argv"], serde_json::json!(argv));
        assert_eq!(parsed["stdin"], "piped-input\n");
    }

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn exec_passthrough_discovers_sibling_release_venv_python() {
    let _one = one_at_a_time();
    let dir = temp_dir("sibling-venv");
    let release = dir.join("release");
    let bin_dir = release.join("bin");
    let venv_bin = release.join(".venv/bin");
    fs::create_dir_all(&bin_dir).unwrap();
    fs::create_dir_all(&venv_bin).unwrap();

    let installed_meiva = bin_dir.join("meiva");
    fs::copy(meiva_bin(), &installed_meiva).unwrap();
    fs::set_permissions(&installed_meiva, fs::Permissions::from_mode(0o755)).unwrap();

    write_mock_script(
        &venv_bin,
        "python",
        r#"#!/usr/bin/env python3
import json, sys
print(json.dumps(sys.argv[1:]))
sys.exit(7)
"#,
    );

    let output = Command::new(&installed_meiva)
        .args(["root", "status", "--json"])
        .env_remove("MEIVA_PYTHON_CLI")
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(7));
    let parsed: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        parsed,
        serde_json::json!([
            "-P",
            "-m",
            "meiva_meta_harness.cli",
            "root",
            "status",
            "--json"
        ])
    );

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn exec_passthrough_handles_double_symlink_into_shared_rust_pool() {
    let _one = one_at_a_time();
    let dir = temp_dir("double-symlink-pool");
    let host = dir.join("host");
    let pool_bin = host.join("shared/rust-builds/deadbeef01234567/bin/meiva");
    let decoy_venv = host.join("shared/rust-builds/deadbeef01234567/.venv/bin/python");
    let release = host.join("releases/rel-42");
    let release_rust_link = release.join("rust-bin/meiva");
    let release_bin_link = release.join("bin/meiva");
    let release_venv_dir = release.join(".venv/bin");
    let user_bin_dir = dir.join("user-bin");
    let user_link = user_bin_dir.join("meiva");

    fs::create_dir_all(pool_bin.parent().unwrap()).unwrap();
    fs::copy(meiva_bin(), &pool_bin).unwrap();
    fs::set_permissions(&pool_bin, fs::Permissions::from_mode(0o755)).unwrap();

    fs::create_dir_all(decoy_venv.parent().unwrap()).unwrap();
    write_mock_script(
        decoy_venv.parent().unwrap(),
        "python",
        "#!/usr/bin/env python3\nimport sys\nsys.exit(99)\n",
    );

    fs::create_dir_all(&release_venv_dir).unwrap();
    write_mock_script(
        &release_venv_dir,
        "python",
        r#"#!/usr/bin/env python3
import json, sys
print(json.dumps(sys.argv[1:]))
sys.exit(9)
"#,
    );

    fs::create_dir_all(release_rust_link.parent().unwrap()).unwrap();
    std::os::unix::fs::symlink(
        "../../../shared/rust-builds/deadbeef01234567/bin/meiva",
        &release_rust_link,
    )
    .unwrap();
    fs::create_dir_all(release_bin_link.parent().unwrap()).unwrap();
    std::os::unix::fs::symlink("../rust-bin/meiva", &release_bin_link).unwrap();
    std::os::unix::fs::symlink(&release, host.join("current")).unwrap();
    fs::create_dir_all(&user_bin_dir).unwrap();
    std::os::unix::fs::symlink(host.join("current/bin/meiva"), &user_link).unwrap();

    let expected = serde_json::json!(["-P", "-m", "meiva_meta_harness.cli", "root", "status"]);
    let bare_path = format!(
        "{}:{}",
        user_bin_dir.display(),
        std::env::var("PATH").unwrap_or_else(|_| "/usr/bin:/bin".to_string())
    );
    for (program, path_env) in [
        (release_bin_link.as_path(), ""),
        (user_link.as_path(), ""),
        (std::path::Path::new("meiva"), bare_path.as_str()),
    ] {
        let mut cmd = Command::new(program);
        cmd.args(["root", "status"]).env_remove("MEIVA_PYTHON_CLI");
        if !path_env.is_empty() {
            cmd.env("PATH", path_env);
        }
        let output = cmd.output().unwrap();
        assert_eq!(
            output.status.code(),
            Some(9),
            "program={} stderr={}",
            program.display(),
            String::from_utf8_lossy(&output.stderr)
        );
        let parsed: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(parsed, expected);
    }

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn exec_passthrough_forwards_non_utf8_argv_bytes_unchanged() {
    let _one = one_at_a_time();
    let dir = temp_dir("non-utf8-argv");
    let mock = write_mock_script(
        &dir,
        "mock-raw-argv.py",
        r#"#!/usr/bin/env python3
import json, os, sys
raw = [list(os.fsencode(a)) for a in sys.argv[1:]]
sys.stdout.write(json.dumps(raw))
"#,
    );
    let bad = OsString::from_vec(vec![b'x', 0xff, 0xfe, b'y']);
    let output = Command::new(meiva_bin())
        .args([OsString::from("agents"), OsString::from("ls"), bad])
        .env("MEIVA_PYTHON_CLI", &mock)
        .output()
        .unwrap();
    assert_eq!(
        output.status.code(),
        Some(0),
        "stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    let parsed: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        parsed,
        serde_json::json!([
            b"agents".to_vec(),
            b"ls".to_vec(),
            vec![b'x', 0xff, 0xfe, b'y']
        ])
    );
    let _ = fs::remove_dir_all(&dir);
}
