//! Integration tests proving `meiva` transparently `exec`s into the Python CLI fallback
//! for cold commands, `--help`, and unrecognized flags while preserving argv, stdio, and exit codes.

use std::fs;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};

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
        serde_json::json!(["-m", "meiva_meta_harness.cli", "root", "status", "--json"])
    );

    let _ = fs::remove_dir_all(&dir);
}
