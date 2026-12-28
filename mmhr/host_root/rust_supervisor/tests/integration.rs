use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::os::unix::fs::{symlink, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Barrier, Mutex};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use flate2::write::GzEncoder;
use flate2::Compression;
use meiva_host_root::auth::verify_bearer;
use meiva_host_root::config::{
    capture_root_sha, load_root_config, read_bearer_token, validate_peer_bind,
};
use meiva_host_root::fs_ops::{atomic_symlink, read_symlink_target, HostLayout};
use meiva_host_root::host_units::{
    FakeUnitRenderer, HostUnits, NoopPermissionsHelperConverger, PermissionsHelperConverger,
    ReleaseUnitRenderer, RenderedUnit, SubprocessUnitRenderer,
};
use meiva_host_root::lifecycle::{Clock, FakeHostProber, RootRuntime};
use meiva_host_root::plist::{bridge_release_python, discover_bridges};
use meiva_host_root::server::RootServer;
use meiva_host_root::stage_builder::{FakeStageBuilder, StageBuilder, SubprocessStageBuilder};
use meiva_host_root::supervisor::FakeSupervisor;
use meiva_host_root::wire::{
    RELEASE_RECORD, RELEASE_SCHEMA, ROOT_ACTIVATE_PATH, ROOT_RELEASE_ID_HEADER,
    ROOT_RELEASE_SHA_HEADER, ROOT_STAGE_PATH, ROOT_START_PATH, ROOT_STATUS_PATH, ROOT_STOP_PATH,
};
use serde_json::{json, Value};
use tar::{Builder, EntryType, Header};

const TEST_TOKEN: &str = "rust-root-test-bearer-token-0123456789";
const SHA_A: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const SHA_B: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const REL_A: &str = "rel-aaaaaaaaaa";
const REL_B: &str = "rel-bbbbbbbbbb";

static DIR_COUNTER: AtomicU64 = AtomicU64::new(0);

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(label: &str) -> Self {
        let seq = DIR_COUNTER.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "meiva-host-root-test-{label}-{}-{seq}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        Self { path: dir }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

struct FakeClock {
    inner: Mutex<(SystemTime, f64)>,
}

impl FakeClock {
    fn new() -> Self {
        let start = UNIX_EPOCH + Duration::from_secs(1_798_000_000);
        Self {
            inner: Mutex::new((start, 0.0)),
        }
    }
}

impl Clock for FakeClock {
    fn now_utc(&self) -> SystemTime {
        self.inner.lock().expect("clock lock").0
    }

    fn monotonic_s(&self) -> f64 {
        self.inner.lock().expect("clock lock").1
    }

    fn sleep(&self, duration: Duration) {
        let mut g = self.inner.lock().expect("clock lock");
        g.0 += duration;
        g.1 += duration.as_secs_f64();
    }
}

fn write_file(path: &Path, content: &[u8], mode: u32) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).expect("create parent");
    }
    let mut f = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .open(path)
        .expect("open file");
    f.write_all(content).expect("write file");
    drop(f);
    fs::set_permissions(path, fs::Permissions::from_mode(mode)).expect("chmod");
}

fn release_record_json(sha: &str) -> String {
    serde_json::to_string_pretty(&json!({
        "schema": RELEASE_SCHEMA,
        "commit": sha,
        "code_version": 1,
        "committed_at": "2026-12-25T08:00:00+00:00"
    }))
    .expect("json")
}

fn write_plist(path: &Path, label: &str, args: &[&str]) {
    let args_xml: String = args
        .iter()
        .map(|a| format!("<string>{a}</string>"))
        .collect();
    let xml = format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>{args_xml}</array>
</dict>
</plist>
"#
    );
    write_file(path, xml.as_bytes(), 0o600);
}

fn build_raw_traversal_archive(name: &str, data: &[u8]) -> Vec<u8> {
    let mut header = [0u8; 512];
    let name_bytes = name.as_bytes();
    header[..name_bytes.len()].copy_from_slice(name_bytes);
    header[100..108].copy_from_slice(b"0000644\0");
    header[108..116].copy_from_slice(b"0000000\0");
    header[116..124].copy_from_slice(b"0000000\0");
    let size_oct = format!("{:011o}\0", data.len());
    header[124..136].copy_from_slice(size_oct.as_bytes());
    header[136..148].copy_from_slice(b"00000000000\0");
    header[148..156].copy_from_slice(b"        ");
    header[156] = b'0';
    header[257..263].copy_from_slice(b"ustar\0");
    header[263..265].copy_from_slice(b"00");
    let sum: u32 = header.iter().map(|&b| u32::from(b)).sum();
    let sum_oct = format!("{sum:06o}\0 ");
    header[148..156].copy_from_slice(sum_oct.as_bytes());

    let mut enc = GzEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(&header).expect("write tar hdr");
    enc.write_all(data).expect("write tar body");
    let pad = (512 - (data.len() % 512)) % 512;
    if pad > 0 {
        enc.write_all(&vec![0u8; pad]).expect("write pad");
    }
    enc.write_all(&[0u8; 1024]).expect("write eof");
    enc.finish().expect("finish gzip")
}

fn build_archive(entries: &[(&str, EntryType, &[u8], Option<&str>)]) -> Vec<u8> {
    let enc = GzEncoder::new(Vec::new(), Compression::fast());
    let mut builder = Builder::new(enc);
    for (name, etype, data, link_target) in entries {
        let mut hdr = Header::new_gnu();
        hdr.set_entry_type(*etype);
        hdr.set_mode(0o644);
        hdr.set_size(data.len() as u64);
        if let Some(target) = link_target {
            builder
                .append_link(&mut hdr, *name, *target)
                .expect("append link");
        } else {
            hdr.set_cksum();
            builder
                .append_data(&mut hdr, *name, *data)
                .expect("append data");
        }
    }
    builder
        .into_inner()
        .expect("finish tar")
        .finish()
        .expect("finish gzip")
}

fn http_call(
    port: u16,
    method: &str,
    path: &str,
    headers: &[(&str, &str)],
    body: &[u8],
) -> (u16, String) {
    let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect");
    stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .expect("timeout");
    let mut req = format!(
        "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nContent-Length: {}\r\n",
        body.len()
    );
    for (k, v) in headers {
        req.push_str(&format!("{k}: {v}\r\n"));
    }
    req.push_str("\r\n");
    stream.write_all(req.as_bytes()).expect("write headers");
    stream.write_all(body).expect("write body");
    stream.flush().expect("flush");

    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    reader.read_line(&mut status_line).expect("status line");
    let status: u16 = status_line
        .split_whitespace()
        .nth(1)
        .expect("status code")
        .parse()
        .expect("u16");
    let mut content_length: Option<usize> = None;
    loop {
        let mut line = String::new();
        reader.read_line(&mut line).expect("header");
        if line == "\r\n" || line == "\n" || line.is_empty() {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            if k.eq_ignore_ascii_case("content-length") {
                content_length = v.trim().parse().ok();
            }
        }
    }
    let mut out = Vec::new();
    if let Some(len) = content_length {
        out.resize(len, 0);
        reader.read_exact(&mut out).expect("body");
    } else {
        let _ = reader.read_to_end(&mut out);
    }
    (status, String::from_utf8_lossy(&out).into_owned())
}

struct SlowFakeClock {
    started: Arc<Barrier>,
    release: Arc<Barrier>,
    inner: Mutex<(SystemTime, f64)>,
}

impl Clock for SlowFakeClock {
    fn now_utc(&self) -> SystemTime {
        self.inner.lock().expect("clock lock").0
    }

    fn monotonic_s(&self) -> f64 {
        self.inner.lock().expect("clock lock").1
    }

    fn sleep(&self, duration: Duration) {
        if duration == Duration::from_millis(250) {
            let _ = self.started.wait();
            let _ = self.release.wait();
        }
        let mut g = self.inner.lock().expect("clock lock");
        g.0 += duration;
        g.1 += duration.as_secs_f64();
    }
}

struct TestEnv {
    _tmp: TempDir,
    host_home: PathBuf,
    meiva_home: PathBuf,
    agents_dir: PathBuf,
    server: RootServer,
    supervisor: Arc<FakeSupervisor>,
}

impl TestEnv {
    fn new(label: &str, with_bridge: bool, op_delay: Duration, max_archive_bytes: u64) -> Self {
        let tmp = TempDir::new(label);
        let user_home = tmp.path.join("user");
        let host_home = tmp.path.join("host");
        let meiva_home = user_home.join(".meiva");
        let agents_dir = user_home.join("Library").join("LaunchAgents");
        fs::create_dir_all(&agents_dir).expect("agents dir");
        fs::create_dir_all(&host_home).expect("host dir");
        fs::create_dir_all(&meiva_home).expect("meiva dir");
        write_file(
            &host_home.join("meiva.token"),
            format!("{TEST_TOKEN}\n").as_bytes(),
            0o600,
        );
        let host_json = json!({
            "node": "demo",
            "cluster": "test",
            "port": 18281,
            "deploy": {
                "python_bin": "/opt/toolchain/bin/python3.12",
                "uv_bin": "/opt/toolchain/bin/uv",
                "host_label": "meiva.host.demo",
                "web_label": "meiva.web.demo",
                "browser_port": 8280,
                "web_port": 8290,
                "root_port": 18283,
                "min_free_mb": 128,
                "host": {
                    "browser_session_db": host_home.join("state/sessions.sqlite3").display().to_string()
                }
            }
        });
        write_file(
            &host_home.join("host.json"),
            serde_json::to_string_pretty(&host_json)
                .expect("json")
                .as_bytes(),
            0o600,
        );
        let layout = HostLayout::new(host_home.clone());
        let rel_a = layout.releases_dir().join(REL_A);
        write_file(
            &rel_a.join(RELEASE_RECORD),
            release_record_json(SHA_A).as_bytes(),
            0o644,
        );
        atomic_symlink(&layout.current_link(), &rel_a).expect("current symlink");

        let resolved_host = fs::canonicalize(&host_home).expect("canon host");
        let node_entry = resolved_host.join("bin").join("node_entry.py");
        let web_entry = resolved_host.join("bin").join("web_entry.py");
        let host_str = resolved_host.display().to_string();
        let node_entry_s = node_entry.display().to_string();
        let web_entry_s = web_entry.display().to_string();
        write_plist(
            &agents_dir.join("meiva.host.demo.plist"),
            "meiva.host.demo",
            &[
                "/opt/toolchain/bin/python3.12",
                &node_entry_s,
                "--home",
                &host_str,
            ],
        );
        write_plist(
            &agents_dir.join("meiva.web.demo.plist"),
            "meiva.web.demo",
            &[
                "/opt/toolchain/bin/python3.12",
                &web_entry_s,
                "--home",
                &host_str,
                "--port",
                "8290",
            ],
        );
        if with_bridge {
            write_plist(
                &agents_dir.join("meiva.bridge.sample.plist"),
                "meiva.bridge.sample",
                &["/old/python", "--unit", "1"],
            );
        }

        let config = load_root_config(&host_home, &user_home, Some(agents_dir.clone()))
            .expect("load config");
        let supervisor = Arc::new(FakeSupervisor::new(config.host_home.clone()));
        let _ = supervisor.seed_running("meiva.host.demo", Some(REL_A), vec![18281]);
        let _ = supervisor.seed_running("meiva.web.demo", Some(REL_A), vec![8290]);
        if with_bridge {
            let _ = supervisor.seed_running("meiva.bridge.sample", None, Vec::new());
        }
        let runtime = Arc::new(RootRuntime {
            config: config.clone(),
            supervisor: supervisor.clone(),
            prober: Arc::new(FakeHostProber::new(config.host_home.clone())),
            clock: Arc::new(FakeClock::new()),
            stage_builder: Arc::new(FakeStageBuilder),
            unit_renderer: Arc::new(FakeUnitRenderer),
            helper_converger: Arc::new(NoopPermissionsHelperConverger),
            uid: 501,
            root_pid: std::process::id(),
            root_sha: Some(SHA_A.to_owned()),
            op_delay,
        });
        let server = RootServer::bind("127.0.0.1:0", runtime, max_archive_bytes).expect("bind");
        Self {
            _tmp: tmp,
            host_home: config.host_home,
            meiva_home: config.meiva_home,
            agents_dir,
            server,
            supervisor,
        }
    }

    fn auth(&self) -> String {
        format!("Bearer {TEST_TOKEN}")
    }
}

#[test]
fn auth_and_strict_schema_enforcement() {
    let env = TestEnv::new("auth", false, Duration::ZERO, 1024 * 1024);
    let port = env.server.port();

    assert!(verify_bearer(Some(&env.auth()), TEST_TOKEN));
    assert!(!verify_bearer(Some("Bearer wrong"), TEST_TOKEN));
    assert!(!verify_bearer(Some("Bearer short"), TEST_TOKEN));
    assert!(!verify_bearer(None, TEST_TOKEN));
    assert!(!verify_bearer(Some("Bearer "), ""));

    // Missing / wrong bearer -> 401.
    let (code, body) = http_call(port, "GET", ROOT_STATUS_PATH, &[], &[]);
    assert_eq!(code, 401);
    assert!(body.contains("unauthorized"));

    let (code, _) = http_call(
        port,
        "GET",
        ROOT_STATUS_PATH,
        &[("Authorization", "Bearer nope")],
        &[],
    );
    assert_eq!(code, 401);

    // Speculative `/root/v1/health` and `/root/v1/rollback` routes are not exposed (HTTP 404).
    let auth = env.auth();
    let (code, body) = http_call(
        port,
        "GET",
        "/root/v1/health",
        &[("Authorization", &auth)],
        &[],
    );
    assert_eq!(code, 404, "{body}");
    let (code, body) = http_call(
        port,
        "POST",
        "/root/v1/rollback",
        &[("Authorization", &auth)],
        b"{}",
    );
    assert_eq!(code, 404, "{body}");

    // Status succeeds with valid token; `degraded` omitted when empty.

    let (code, body) = http_call(
        port,
        "GET",
        ROOT_STATUS_PATH,
        &[("Authorization", &auth)],
        &[],
    );
    assert_eq!(code, 200);
    let status: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(status["current_release"], REL_A);
    assert!(status["previous_release"].is_null());
    assert_eq!(status["host_healthy"], true);
    assert_eq!(status["web_healthy"], true);
    assert!(status.get("degraded").is_none());

    // Unknown field, bad type, traversal release_id, and invalid timeouts -> 400.
    for bad in [
        r#"{"unexpected":true}"#,
        r#"{"include_bridges":1}"#,
        r#"{"drain_timeout_s":-1}"#,
        r#"{"health_timeout_s":0}"#,
    ] {
        let (code, _) = http_call(
            port,
            "POST",
            ROOT_STOP_PATH,
            &[("Authorization", &auth)],
            bad.as_bytes(),
        );
        assert_eq!(code, 400, "expected 400 for {bad}");
    }
    let (code, _) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        br#"{"release_id":"rel..escape"}"#,
    );
    assert_eq!(code, 400);

    // Missing/empty body on activate -> 400.
    let (code, _) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        b"",
    );
    assert_eq!(code, 400);

    // World-readable token and symlink token fail closed with 503.
    let tok_path = env.host_home.join("meiva.token");
    fs::set_permissions(&tok_path, fs::Permissions::from_mode(0o644)).expect("chmod 644");
    assert!(read_bearer_token(&env.host_home).is_none());
    let (code, _) = http_call(
        port,
        "GET",
        ROOT_STATUS_PATH,
        &[("Authorization", &auth)],
        &[],
    );
    assert_eq!(code, 503);

    let real_tok = env.host_home.join("real.token");
    write_file(&real_tok, format!("{TEST_TOKEN}\n").as_bytes(), 0o600);
    fs::remove_file(&tok_path).expect("rm");
    symlink(&real_tok, &tok_path).expect("symlink");
    assert!(read_bearer_token(&env.host_home).is_none());

    env.server.shutdown();
}

#[test]
fn stop_start_downtime_and_idempotent_cleanup() {
    let env = TestEnv::new("stopstart", false, Duration::ZERO, 1024 * 1024);
    let port = env.server.port();
    let auth = env.auth();
    let layout = HostLayout::new(env.host_home.clone());

    let (code, body) = http_call(
        port,
        "POST",
        ROOT_STOP_PATH,
        &[("Authorization", &auth)],
        b"",
    );
    assert_eq!(code, 200, "{body}");
    let reply: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(reply["ok"], true);
    assert_eq!(reply["action"], "stop");
    assert!(layout.last_stop_path().is_file());
    let last_stop: Value =
        serde_json::from_str(&fs::read_to_string(layout.last_stop_path()).expect("read"))
            .expect("json");
    assert_eq!(last_stop["previous_release"], REL_A);
    assert_eq!(last_stop["quiesce_drained"], true);

    let (code, body) = http_call(
        port,
        "POST",
        ROOT_START_PATH,
        &[("Authorization", &auth)],
        b"{}",
    );
    assert_eq!(code, 200, "{body}");
    let reply: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(reply["ok"], true);
    assert_eq!(reply["action"], "start");
    assert!(!layout.last_stop_path().exists());
    let last_start: Value =
        serde_json::from_str(&fs::read_to_string(layout.last_start_path()).expect("read"))
            .expect("json");
    assert_eq!(last_start["release_id"], REL_A);
    assert!(last_start["downtime"]["offline_window_s"].is_number());

    // Second start is idempotent without `last-stop.json`.
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_START_PATH,
        &[("Authorization", &auth)],
        b"",
    );
    assert_eq!(code, 200, "{body}");
    assert!(!layout.last_stop_path().exists());

    env.server.shutdown();
}

#[test]
fn stage_activate_rollback_and_bridge_retarget() {
    let env = TestEnv::new("lifecycle", true, Duration::ZERO, 256 * 1024);
    let port = env.server.port();
    let auth = env.auth();
    let layout = HostLayout::new(env.host_home.clone());

    // Rollback route removed; reverting uses explicit activate with old release_id.
    let (code, body) = http_call(
        port,
        "POST",
        "/root/v1/rollback",
        &[("Authorization", &auth)],
        b"{}",
    );
    assert_eq!(code, 404, "{body}");

    // Activate missing release fails closed with HTTP 500 and leaves `current` intact.
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        br#"{"release_id":"rel-missing"}"#,
    );
    assert_eq!(code, 500, "{body}");
    assert_eq!(
        read_symlink_target(&layout.current_link())
            .and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned())),
        Some(REL_A.to_owned())
    );

    // Malicious tar traversal rejected.
    let evil = build_raw_traversal_archive("../escape.txt", b"boom");
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_STAGE_PATH,
        &[
            ("Authorization", &auth),
            (ROOT_RELEASE_ID_HEADER, REL_B),
            (ROOT_RELEASE_SHA_HEADER, SHA_B),
        ],
        &evil,
    );
    assert_eq!(code, 400, "{body}");

    // Relative symlink escape rejected.
    let evil_rel_link =
        build_archive(&[("sub/bad", EntryType::Symlink, b"", Some("../../etc/passwd"))]);
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_STAGE_PATH,
        &[
            ("Authorization", &auth),
            (ROOT_RELEASE_ID_HEADER, REL_B),
            (ROOT_RELEASE_SHA_HEADER, SHA_B),
        ],
        &evil_rel_link,
    );
    assert_eq!(code, 400, "{body}");

    // Absolute symlink escape rejected.
    let evil_link = build_archive(&[("badlink", EntryType::Symlink, b"", Some("/etc/passwd"))]);
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_STAGE_PATH,
        &[
            ("Authorization", &auth),
            (ROOT_RELEASE_ID_HEADER, REL_B),
            (ROOT_RELEASE_SHA_HEADER, SHA_B),
        ],
        &evil_link,
    );
    assert_eq!(code, 400, "{body}");

    // Restaging currently active release rejected.
    let record_a = release_record_json(SHA_A);
    let archive_a = build_archive(&[(
        RELEASE_RECORD,
        EntryType::Regular,
        record_a.as_bytes(),
        None,
    )]);
    let (code, _) = http_call(
        port,
        "POST",
        ROOT_STAGE_PATH,
        &[
            ("Authorization", &auth),
            (ROOT_RELEASE_ID_HEADER, REL_A),
            (ROOT_RELEASE_SHA_HEADER, SHA_A),
        ],
        &archive_a,
    );
    assert_eq!(code, 400);

    // Oversized upload rejected with 413.
    let oversized = vec![0u8; 300 * 1024];
    let (code, _) = http_call(
        port,
        "POST",
        ROOT_STAGE_PATH,
        &[
            ("Authorization", &auth),
            (ROOT_RELEASE_ID_HEADER, REL_B),
            (ROOT_RELEASE_SHA_HEADER, SHA_B),
        ],
        &oversized,
    );
    assert_eq!(code, 413);

    // Valid wrapped release archive stages cleanly and writes stage_timings.
    let record_b = release_record_json(SHA_B);
    let archive_b = build_archive(&[
        (
            &format!("wrap/{RELEASE_RECORD}"),
            EntryType::Regular,
            record_b.as_bytes(),
            None,
        ),
        (
            "wrap/pyproject.toml",
            EntryType::Regular,
            b"[project]\nname='demo'\n",
            None,
        ),
    ]);
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_STAGE_PATH,
        &[
            ("Authorization", &auth),
            (ROOT_RELEASE_ID_HEADER, REL_B),
            (ROOT_RELEASE_SHA_HEADER, SHA_B),
        ],
        &archive_b,
    );
    assert_eq!(code, 200, "{body}");
    let stage_reply: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(stage_reply["ok"], true);
    assert_eq!(
        stage_reply["staged_bridges"],
        json!(["meiva.bridge.sample"])
    );

    // Seed staged bridge venv python binary so bridge retargeting runs.
    let bridge_py = env
        .meiva_home
        .join("bridge/releases")
        .join(REL_B)
        .join(".venv/bin/python");
    write_file(&bridge_py, b"#!/bin/sh\n", 0o755);

    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        format!(r#"{{"release_id":"{REL_B}","drain_timeout_s":0.0}}"#).as_bytes(),
    );
    assert_eq!(code, 200, "{body}");
    // `exit_flag` is set right after `request.respond(...)` returns so the reply flushes first.
    let mut signaled = false;
    for _ in 0..100 {
        if env.server.should_exit() {
            signaled = true;
            break;
        }
        thread::sleep(Duration::from_millis(10));
    }
    assert!(
        signaled,
        "activating another commit must trigger graceful self-exit after replying"
    );
    let act: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(act["ok"], true);
    assert_eq!(act["current_release"], REL_B);
    assert_eq!(act["previous_release"], REL_A);
    assert_eq!(act["restarted_bridges"], json!(["meiva.bridge.sample"]));

    let bridge_plist =
        fs::read_to_string(env.agents_dir.join("meiva.bridge.sample.plist")).expect("read plist");
    assert!(bridge_plist.contains(&bridge_py.display().to_string()));

    let status_doc: Value = serde_json::from_str(
        &fs::read_to_string(layout.deploy_runs_dir().join(format!("{REL_B}.json"))).expect("read"),
    )
    .expect("json");
    assert_eq!(status_doc["status"], "active");
    assert_eq!(status_doc["ok"], true);
    assert!(status_doc["stage_timings"].is_object());
    assert!(status_doc["timings"]["bridges_s"].is_number());
    assert!(status_doc["downtime"]["service_downtime_s"].is_number());

    // Schema-free revert flips `current` back to REL_A and `previous` to REL_B via activate.
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        format!(r#"{{"release_id":"{REL_A}","include_bridges":false,"force":true}}"#).as_bytes(),
    );
    assert_eq!(code, 200, "{body}");
    let rb: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(rb["ok"], true);
    assert_eq!(rb["release_id"], REL_A);
    assert_eq!(rb["current_release"], REL_A);
    assert_eq!(rb["previous_release"], REL_B);

    let calls = env.supervisor.calls();
    assert!(calls.iter().any(|c| c == "reload:meiva.host.demo"));
    env.server.shutdown();
}

#[test]
fn concurrent_mutations_return_409_while_status_stays_readable() {
    let tmp = TempDir::new("concurrent");
    let user_home = tmp.path.join("user");
    let host_home = tmp.path.join("host");
    let agents_dir = user_home.join("Library").join("LaunchAgents");
    fs::create_dir_all(&agents_dir).expect("agents dir");
    fs::create_dir_all(&host_home).expect("host dir");
    write_file(
        &host_home.join("meiva.token"),
        format!("{TEST_TOKEN}\n").as_bytes(),
        0o600,
    );
    let host_json = json!({
        "node": "demo",
        "cluster": "test",
        "port": 18281,
        "deploy": {
            "python_bin": "/opt/toolchain/bin/python3.12",
            "uv_bin": "/opt/toolchain/bin/uv",
            "host_label": "meiva.host.demo",
            "host": {"browser_session_db": host_home.join("state/sessions.sqlite3").display().to_string()}
        }
    });
    write_file(
        &host_home.join("host.json"),
        serde_json::to_string_pretty(&host_json)
            .expect("json")
            .as_bytes(),
        0o600,
    );
    let config = load_root_config(&host_home, &user_home, Some(agents_dir)).expect("cfg");
    let started = Arc::new(Barrier::new(2));
    let release = Arc::new(Barrier::new(2));
    let clock = Arc::new(SlowFakeClock {
        started: Arc::clone(&started),
        release: Arc::clone(&release),
        inner: Mutex::new((UNIX_EPOCH + Duration::from_secs(1_798_000_000), 0.0)),
    });
    let runtime = Arc::new(RootRuntime {
        config: config.clone(),
        supervisor: Arc::new(FakeSupervisor::new(config.host_home.clone())),
        prober: Arc::new(FakeHostProber::new(config.host_home)),
        clock,
        stage_builder: Arc::new(FakeStageBuilder),
        unit_renderer: Arc::new(FakeUnitRenderer),
        helper_converger: Arc::new(NoopPermissionsHelperConverger),
        uid: 501,
        root_pid: std::process::id(),
        root_sha: Some(SHA_A.to_owned()),
        op_delay: Duration::from_millis(250),
    });
    let server = RootServer::bind("127.0.0.1:0", runtime, 1024 * 1024).expect("bind");
    let port = server.port();
    let auth = format!("Bearer {TEST_TOKEN}");
    let auth_bg = auth.clone();

    let first = thread::spawn(move || {
        http_call(
            port,
            "POST",
            ROOT_STOP_PATH,
            &[("Authorization", &auth_bg)],
            b"{}",
        )
    });
    let _ = started.wait();
    let (conflict_code, conflict_body) = http_call(
        port,
        "POST",
        ROOT_START_PATH,
        &[("Authorization", &auth)],
        b"{}",
    );
    assert_eq!(conflict_code, 409, "{conflict_body}");
    assert!(conflict_body.contains("already in flight"));

    let (status_code, _) = http_call(
        port,
        "GET",
        ROOT_STATUS_PATH,
        &[("Authorization", &auth)],
        &[],
    );
    assert_eq!(status_code, 200);

    let _ = release.wait();
    let (first_code, _) = first.join().expect("join");
    assert_eq!(first_code, 200);
    server.shutdown();
}

#[test]
fn peer_bind_validation_and_subprocess_stage_builder_fail_closed() {
    assert!(validate_peer_bind("127.0.0.1", None).is_ok());
    assert!(validate_peer_bind("10.10.20.30", Some("10.0.0.0/8")).is_ok());
    assert!(validate_peer_bind("8.8.8.8", Some("0.0.0.0/0")).is_err());
    assert!(validate_peer_bind("10.10.20.30", None).is_err());

    let tmp = TempDir::new("stage-fail");
    let cfg_dir = tmp.path.join("host");
    write_file(
        &cfg_dir.join("host.json"),
        serde_json::to_string(&json!({
            "node": "demo",
            "port": 18281,
            "deploy": {
                "python_bin": "/opt/toolchain/bin/interpreter",
                "uv_bin": "/opt/toolchain/bin/uv",
                "host_label": "meiva.host.demo",
                "host": {"browser_session_db": "/tmp/sessions.sqlite3"}
            }
        }))
        .expect("json")
        .as_bytes(),
        0o600,
    );
    let cfg = load_root_config(&cfg_dir, &tmp.path, None).expect("cfg");
    let builder = SubprocessStageBuilder::new(
        Some(tmp.path.join("missing-stage-builder")),
        Duration::from_secs(5),
    );
    let err = builder
        .build(tmp.path.as_path(), REL_B, SHA_B, false, &[], &cfg)
        .expect_err("missing stage builder must fail closed");
    assert!(err.contains("failed spawning"), "{err}");
}

#[test]
fn subprocess_stage_records_prune_summary_and_stays_fail_soft_on_prune_error() {
    for (label, prune_json, expected_status, expect_error) in [
        (
            "prune-ok",
            r#"{"status":"ok","removed":{"releases":["rel-old"],"staging":["stale"]}}"#,
            "ok",
            false,
        ),
        (
            "prune-fail-soft",
            r#"{"status":"failed","removed":{"releases":["rel-old"]},"errors":{"harness":"read-only"}}"#,
            "failed",
            true,
        ),
    ] {
        let tmp = TempDir::new(label);
        let user_home = tmp.path.join("user");
        let host_home = tmp.path.join("host");
        let agents_dir = user_home.join("Library").join("LaunchAgents");
        fs::create_dir_all(&agents_dir).expect("agents dir");
        fs::create_dir_all(&host_home).expect("host dir");
        write_file(
            &host_home.join("meiva.token"),
            format!("{TEST_TOKEN}\n").as_bytes(),
            0o600,
        );
        let host_json = json!({
            "node": "demo",
            "cluster": "test",
            "port": 18281,
            "deploy": {
                "python_bin": "/opt/toolchain/bin/python3.12",
                "uv_bin": "/opt/toolchain/bin/uv",
                "host_label": "meiva.host.demo",
                "min_free_mb": 128,
                "host": {"browser_session_db": host_home.join("state/sessions.sqlite3").display().to_string()}
            }
        });
        write_file(
            &host_home.join("host.json"),
            serde_json::to_string_pretty(&host_json)
                .expect("json")
                .as_bytes(),
            0o600,
        );
        let layout = HostLayout::new(host_home.clone());
        let rel_a = layout.releases_dir().join(REL_A);
        write_file(
            &rel_a.join(RELEASE_RECORD),
            release_record_json(SHA_A).as_bytes(),
            0o644,
        );
        atomic_symlink(&layout.current_link(), &rel_a).expect("current symlink");
        let resolved_host = fs::canonicalize(&host_home).expect("canon host");
        let host_str = resolved_host.display().to_string();
        let node_entry = resolved_host
            .join("bin")
            .join("node_entry.py")
            .display()
            .to_string();
        write_plist(
            &agents_dir.join("meiva.host.demo.plist"),
            "meiva.host.demo",
            &[
                "/opt/toolchain/bin/python3.12",
                &node_entry,
                "--home",
                &host_str,
            ],
        );

        let keep_capture = tmp.path.join("keep.json");
        let script = tmp.path.join("stage.sh");
        let rel_dir = layout.releases_dir().join(REL_B);
        let script_body = format!(
            "#!/bin/sh\nmkdir -p '{}'\ncp \"$1/{RELEASE_RECORD}\" '{}/{RELEASE_RECORD}'\nprintf '%s' \"$8\" > '{}'\nprintf '{{\"staged_bridges\":[],\"prune\":{prune_json},\"prune_s\":0.321}}\\n'\n",
            rel_dir.display(),
            rel_dir.display(),
            keep_capture.display(),
        );
        write_file(&script, script_body.as_bytes(), 0o755);

        let config = load_root_config(&host_home, &user_home, Some(agents_dir)).expect("cfg");
        let supervisor = Arc::new(FakeSupervisor::new(config.host_home.clone()));
        let _ = supervisor.seed_running("meiva.host.demo", Some(REL_A), vec![18281]);
        let runtime = Arc::new(RootRuntime {
            config: config.clone(),
            supervisor,
            prober: Arc::new(FakeHostProber::new(config.host_home)),
            clock: Arc::new(FakeClock::new()),
            stage_builder: Arc::new(SubprocessStageBuilder::new(
                Some(script),
                Duration::from_secs(5),
            )),
            unit_renderer: Arc::new(FakeUnitRenderer),
            helper_converger: Arc::new(NoopPermissionsHelperConverger),
            uid: 501,
            root_pid: std::process::id(),
            root_sha: Some(SHA_A.to_owned()),
            op_delay: Duration::ZERO,
        });
        let server = RootServer::bind("127.0.0.1:0", runtime, 256 * 1024).expect("bind");
        let port = server.port();
        let auth = format!("Bearer {TEST_TOKEN}");
        let record_b = release_record_json(SHA_B);
        let archive_b = build_archive(&[(
            RELEASE_RECORD,
            EntryType::Regular,
            record_b.as_bytes(),
            None,
        )]);

        let (code, body) = http_call(
            port,
            "POST",
            ROOT_STAGE_PATH,
            &[
                ("Authorization", &auth),
                (ROOT_RELEASE_ID_HEADER, REL_B),
                (ROOT_RELEASE_SHA_HEADER, SHA_B),
            ],
            &archive_b,
        );
        assert_eq!(code, 200, "{body}");
        let reply: Value = serde_json::from_str(&body).expect("json");
        assert_eq!(reply["ok"], true);
        assert!(reply.get("prune").is_none());
        assert!(reply.get("prune_s").is_none());

        let keep: Vec<String> =
            serde_json::from_str(&fs::read_to_string(&keep_capture).expect("read keep"))
                .expect("json");
        assert_eq!(keep.len(), 2, "{keep:?}");
        assert!(
            keep.iter()
                .any(|s| s.starts_with("upload-") && s.ends_with(".tar.gz")),
            "{keep:?}"
        );
        assert!(keep.iter().any(|s| s == &format!("root-stage-{REL_B}")));

        let status_path = layout.deploy_runs_dir().join(format!("{REL_B}.json"));
        let doc: Value =
            serde_json::from_str(&fs::read_to_string(&status_path).expect("read status"))
                .expect("json");
        assert_eq!(doc["prune_pending"], false);
        assert_eq!(doc["prune"]["status"], expected_status);
        assert_eq!(doc["stage_timings"]["prune_s"], 0.321);
        if expect_error {
            assert_eq!(doc["prune"]["errors"]["harness"], "read-only");
        } else {
            assert!(doc["prune"].get("errors").is_none());
        }

        // Subsequent activate preserves `prune` and `stage_timings.prune_s`.
        let (act_code, act_body) = http_call(
            port,
            "POST",
            ROOT_ACTIVATE_PATH,
            &[("Authorization", &auth)],
            format!(r#"{{"release_id":"{REL_B}","include_bridges":false,"force":true}}"#)
                .as_bytes(),
        );
        assert_eq!(act_code, 200, "{act_body}");
        let after_doc: Value =
            serde_json::from_str(&fs::read_to_string(&status_path).expect("read status"))
                .expect("json");
        assert_eq!(after_doc["status"], "active");
        assert_eq!(after_doc["prune_pending"], false);
        assert_eq!(after_doc["prune"]["status"], expected_status);
        assert_eq!(after_doc["stage_timings"]["prune_s"], 0.321);

        server.shutdown();
    }
}

#[test]
fn back_to_back_mutations_never_return_spurious_409() {
    let env = TestEnv::new("serial-race", false, Duration::ZERO, 256 * 1024);
    let port = env.server.port();
    let auth = env.auth();
    let evil = build_raw_traversal_archive("../escape.txt", b"boom");

    for iter in 0..100 {
        let (code, body) = http_call(
            port,
            "POST",
            ROOT_STAGE_PATH,
            &[
                ("Authorization", &auth),
                (ROOT_RELEASE_ID_HEADER, REL_B),
                (ROOT_RELEASE_SHA_HEADER, SHA_B),
            ],
            &evil,
        );
        assert_eq!(code, 400, "iter={iter} stage body={body}");

        let (code, body) = http_call(
            port,
            "POST",
            ROOT_STOP_PATH,
            &[("Authorization", &auth)],
            br#"{"drain_timeout_s":0.0}"#,
        );
        assert_eq!(code, 200, "iter={iter} stop body={body}");

        let (code, body) = http_call(
            port,
            "POST",
            ROOT_START_PATH,
            &[("Authorization", &auth)],
            b"{}",
        );
        assert_eq!(code, 200, "iter={iter} start body={body}");
    }

    env.server.shutdown();
}

struct StaticUnitRenderer {
    units: Mutex<HostUnits>,
    edit_host_json_on_render: Option<PathBuf>,
}

impl ReleaseUnitRenderer for StaticUnitRenderer {
    fn render(
        &self,
        _release_dir: &Path,
        _config: &meiva_host_root::config::RootConfig,
    ) -> Result<HostUnits, String> {
        if let Some(path) = &self.edit_host_json_on_render {
            let mut text = fs::read_to_string(path).map_err(|e| e.to_string())?;
            text.push('\n');
            fs::write(path, text).map_err(|e| e.to_string())?;
        }
        Ok(self.units.lock().expect("units lock").clone())
    }
}

fn plist_xml(label: &str, args: &[&str]) -> String {
    let args_xml: String = args
        .iter()
        .map(|a| format!("<string>{a}</string>"))
        .collect();
    format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>{args_xml}</array>
</dict>
</plist>
"#
    )
}

#[test]
fn activate_and_start_render_units_install_launchers_remove_replaced_and_guard_edits() {
    let tmp = TempDir::new("host-units-parity");
    let user_home = tmp.path.join("user");
    let host_home = tmp.path.join("host");
    let agents_dir = user_home.join("Library").join("LaunchAgents");
    fs::create_dir_all(&agents_dir).expect("agents dir");
    fs::create_dir_all(&host_home).expect("host dir");
    write_file(
        &host_home.join("meiva.token"),
        format!("{TEST_TOKEN}\n").as_bytes(),
        0o600,
    );
    let host_json_path = host_home.join("host.json");
    let host_json = json!({
        "node": "demo",
        "cluster": "test",
        "port": 18281,
        "deploy": {
            "python_bin": "/opt/toolchain/bin/python3.12",
            "uv_bin": "/opt/toolchain/bin/uv",
            "host_label": "meiva.host.demo",
            "min_free_mb": 128,
            "host": {"browser_session_db": host_home.join("state/sessions.sqlite3").display().to_string()}
        }
    });
    write_file(
        &host_json_path,
        serde_json::to_string_pretty(&host_json)
            .expect("json")
            .as_bytes(),
        0o600,
    );
    let layout = HostLayout::new(host_home.clone());
    let rel_a = layout.releases_dir().join(REL_A);
    let rel_b = layout.releases_dir().join(REL_B);
    write_file(
        &rel_a.join(RELEASE_RECORD),
        release_record_json(SHA_A).as_bytes(),
        0o644,
    );
    write_file(
        &rel_b.join(RELEASE_RECORD),
        release_record_json(SHA_B).as_bytes(),
        0o644,
    );
    atomic_symlink(&layout.current_link(), &rel_a).expect("current");

    let resolved_host = fs::canonicalize(&host_home).expect("canon host");
    let host_str = resolved_host.display().to_string();
    let node_entry = resolved_host
        .join("bin")
        .join("node_entry.py")
        .display()
        .to_string();
    write_plist(
        &agents_dir.join("meiva.host.demo.plist"),
        "meiva.host.demo",
        &[
            "/opt/toolchain/bin/python3.12",
            &node_entry,
            "--home",
            &host_str,
        ],
    );
    write_plist(
        &agents_dir.join("meiva.host.demo.sidecar.old.plist"),
        "meiva.host.demo.sidecar.old",
        &[
            "/opt/toolchain/bin/python3.12",
            &node_entry,
            "--home",
            &host_str,
            "--module",
            "old_mod",
        ],
    );
    // Stranger plist with a conflicting label must be refused before stopping anything.
    write_plist(
        &agents_dir.join("meiva.host.demo.sidecar.taken.plist"),
        "meiva.host.demo.sidecar.taken",
        &[
            "/other/python",
            "/other/bin/node_entry.py",
            "--home",
            "/other",
        ],
    );

    let mut launchers = BTreeMap::new();
    launchers.insert("node_entry.py".to_owned(), "#!/bin/sh\n# v2\n".to_owned());
    let mut problems = BTreeMap::new();
    problems.insert("broken".to_owned(), "bad config".to_owned());

    let new_host_plist = plist_xml(
        "meiva.host.demo",
        &["/new/python", &node_entry, "--home", &host_str],
    );
    let new_sidecar_plist = plist_xml(
        "meiva.host.demo.sidecar.keep",
        &[
            "/new/python",
            &node_entry,
            "--home",
            &host_str,
            "--module",
            "keep_mod",
        ],
    );
    let renderer = Arc::new(StaticUnitRenderer {
        units: Mutex::new(HostUnits {
            units: vec![
                RenderedUnit {
                    kind: "host".to_owned(),
                    label: "meiva.host.demo".to_owned(),
                    plist: new_host_plist,
                },
                RenderedUnit {
                    kind: "keep".to_owned(),
                    label: "meiva.host.demo.sidecar.keep".to_owned(),
                    plist: new_sidecar_plist,
                },
            ],
            launchers,
            problems,
        }),
        edit_host_json_on_render: None,
    });
    let config = load_root_config(&host_home, &user_home, Some(agents_dir.clone())).expect("cfg");
    let supervisor = Arc::new(FakeSupervisor::new(config.host_home.clone()));
    let _ = supervisor.seed_running("meiva.host.demo", Some(REL_A), vec![18281]);
    let _ = supervisor.seed_running("meiva.host.demo.sidecar.old", Some(REL_A), Vec::new());

    let runtime = Arc::new(RootRuntime {
        config: config.clone(),
        supervisor,
        prober: Arc::new(FakeHostProber::new(config.host_home.clone())),
        clock: Arc::new(FakeClock::new()),
        stage_builder: Arc::new(FakeStageBuilder),
        unit_renderer: renderer.clone(),
        helper_converger: Arc::new(NoopPermissionsHelperConverger),
        uid: 501,
        root_pid: std::process::id(),
        root_sha: Some(SHA_A.to_owned()),
        op_delay: Duration::ZERO,
    });
    let server = RootServer::bind("127.0.0.1:0", runtime, 256 * 1024).expect("bind");
    let port = server.port();
    let auth = format!("Bearer {TEST_TOKEN}");

    // `start` refuses a running host whose settings differ from freshly rendered units.
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_START_PATH,
        &[("Authorization", &auth)],
        b"{}",
    );
    assert_eq!(code, 500, "{body}");
    assert!(body.contains("other settings"), "{body}");

    // `activate` installs launchers, removes replaced sidecar, reloads new units, updates PATH link,
    // and surfaces unit `problems` in `degraded`.
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        format!(r#"{{"release_id":"{REL_B}","include_bridges":false,"force":true}}"#).as_bytes(),
    );
    assert_eq!(code, 200, "{body}");
    let act: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(act["ok"], true);
    assert_eq!(
        act["restarted_services"],
        json!(["host", "keep"]),
        "restarted mismatch: {act}"
    );
    assert!(
        act["degraded"]
            .as_array()
            .is_some_and(|a| a.iter().any(|v| v == "broken: bad config")),
        "{act}"
    );
    assert!(fs::read_to_string(layout.bin_dir().join("node_entry.py"))
        .expect("launcher")
        .contains("# v2"));
    assert!(!agents_dir
        .join("meiva.host.demo.sidecar.old.plist")
        .exists());
    assert!(agents_dir
        .join("meiva.host.demo.sidecar.keep.plist")
        .is_file());
    assert!(fs::read_to_string(agents_dir.join("meiva.host.demo.plist"))
        .expect("host plist")
        .contains("/new/python"));
    let meiva_link = config.user_home.join(".local").join("bin").join("meiva");
    assert_eq!(
        fs::read_link(&meiva_link).expect("meiva link"),
        HostLayout::new(config.host_home.clone())
            .current_link()
            .join("bin")
            .join("meiva")
    );
    let status_doc: Value = serde_json::from_str(
        &fs::read_to_string(layout.deploy_runs_dir().join(format!("{REL_B}.json"))).expect("read"),
    )
    .expect("json");
    assert_eq!(status_doc["removed_services"], json!(["old"]));

    // Label owned by another home is refused by `require_free_labels`.
    renderer
        .units
        .lock()
        .expect("lock")
        .units
        .push(RenderedUnit {
            kind: "taken".to_owned(),
            label: "meiva.host.demo.sidecar.taken".to_owned(),
            plist: plist_xml(
                "meiva.host.demo.sidecar.taken",
                &[
                    "/new/python",
                    &node_entry,
                    "--home",
                    &host_str,
                    "--module",
                    "taken_mod",
                ],
            ),
        });
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        format!(r#"{{"release_id":"{REL_A}","include_bridges":false,"force":true}}"#).as_bytes(),
    );
    assert_eq!(code, 500, "{body}");
    assert!(body.contains("not of this Host home"), "{body}");

    // `SubprocessUnitRenderer` fails closed when `<release>/.venv/bin/python` is missing.
    let err = SubprocessUnitRenderer::new(Duration::from_secs(5))
        .render(&rel_a, &config)
        .expect_err("missing python must fail");
    assert!(err.contains("failed spawning"), "{err}");

    server.shutdown();
}

#[test]
fn prepare_release_rejects_concurrent_host_json_edit() {
    let tmp = TempDir::new("concurrent-host-json");
    let user_home = tmp.path.join("user");
    let host_home = tmp.path.join("host");
    let agents_dir = user_home.join("Library").join("LaunchAgents");
    fs::create_dir_all(&agents_dir).expect("agents dir");
    fs::create_dir_all(&host_home).expect("host dir");
    let host_json_path = host_home.join("host.json");
    write_file(
        &host_json_path,
        serde_json::to_string(&json!({
            "node": "demo",
            "port": 18281,
            "deploy": {
                "python_bin": "/opt/toolchain/bin/python3.12",
                "uv_bin": "/opt/toolchain/bin/uv",
                "host_label": "meiva.host.demo",
                "host": {"browser_session_db": "/tmp/sessions.sqlite3"}
            }
        }))
        .expect("json")
        .as_bytes(),
        0o600,
    );
    let config = load_root_config(&host_home, &user_home, Some(agents_dir)).expect("cfg");
    let resolved_host = fs::canonicalize(&host_home).expect("canon");
    let node_entry = resolved_host
        .join("bin/node_entry.py")
        .display()
        .to_string();
    let host_str = resolved_host.display().to_string();
    let renderer = StaticUnitRenderer {
        units: Mutex::new(HostUnits {
            units: vec![RenderedUnit {
                kind: "host".to_owned(),
                label: "meiva.host.demo".to_owned(),
                plist: plist_xml(
                    "meiva.host.demo",
                    &[
                        "/opt/toolchain/bin/python3.12",
                        &node_entry,
                        "--home",
                        &host_str,
                    ],
                ),
            }],
            launchers: BTreeMap::new(),
            problems: BTreeMap::new(),
        }),
        edit_host_json_on_render: Some(config.config_path.clone()),
    };
    let supervisor = FakeSupervisor::new(config.host_home.clone());
    let err = meiva_host_root::host_units::prepare_release(
        tmp.path.as_path(),
        &config,
        &renderer,
        &supervisor,
        501,
    )
    .err()
    .expect("concurrent edit must fail");
    assert!(err.contains("edited while it was read"), "{err}");
}

#[test]
fn capture_root_sha_prefers_compiled_then_argv0_then_current_and_stays_immutable() {
    let tmp = TempDir::new("capture-root-sha");
    let host_home = tmp.path.join("host");
    let layout = HostLayout::new(host_home.clone());
    let rel_a = layout.releases_dir().join(REL_A);
    let rel_b = layout.releases_dir().join(REL_B);
    let pool_bin = host_home.join("shared/rust-builds/deadbeef/bin/meiva-host-root");
    write_file(&pool_bin, b"#!/bin/sh\n", 0o755);
    write_file(
        &rel_a.join(RELEASE_RECORD),
        release_record_json(SHA_A).as_bytes(),
        0o644,
    );
    write_file(
        &rel_b.join(RELEASE_RECORD),
        release_record_json(SHA_B).as_bytes(),
        0o644,
    );
    let rel_a_rust_bin = rel_a.join("rust-bin/meiva-host-root");
    fs::create_dir_all(rel_a_rust_bin.parent().expect("parent")).expect("mkdir");
    symlink(&pool_bin, &rel_a_rust_bin).expect("symlink pool");
    atomic_symlink(&layout.current_link(), &rel_a).expect("current -> A");

    // 1. Explicit compile-time SHA wins when non-empty.
    assert_eq!(
        capture_root_sha(Some(SHA_B), Some(&rel_a_rust_bin), &host_home).as_deref(),
        Some(SHA_B)
    );
    // 2. Un-canonicalized argv[0] inside `<release>/rust-bin/` resolves release record,
    //    never following into `shared/rust-builds/<hash>/bin/`.
    let via_current = layout.current_link().join("rust-bin/meiva-host-root");
    assert_eq!(
        capture_root_sha(None, Some(&via_current), &host_home).as_deref(),
        Some(SHA_A)
    );
    let via_rel_a = capture_root_sha(Some(""), Some(&rel_a_rust_bin), &host_home);
    assert_eq!(via_rel_a.as_deref(), Some(SHA_A));

    // Flip `current` to REL_B; the captured value stays SHA_A and a non-rust-bin argv[0]
    // falls back to the active `<host_home>/current` record.
    atomic_symlink(&layout.current_link(), &rel_b).expect("current -> B");
    assert_eq!(via_rel_a.as_deref(), Some(SHA_A));
    let standalone_bin = tmp.path.join("target/release/meiva-host-root");
    assert_eq!(
        capture_root_sha(None, Some(&standalone_bin), &host_home).as_deref(),
        Some(SHA_B)
    );
    assert_eq!(
        capture_root_sha(None, Some(&rel_a_rust_bin), &host_home).as_deref(),
        Some(SHA_A)
    );
}

#[test]
fn activate_same_commit_or_failure_does_not_exit_but_new_commit_exits_zero() {
    let tmp = TempDir::new("self-exit-daemon");
    let user_home = tmp.path.join("user");
    let host_home = tmp.path.join("host");
    let agents_dir = user_home.join("Library").join("LaunchAgents");
    fs::create_dir_all(&agents_dir).expect("agents dir");
    fs::create_dir_all(&host_home).expect("host dir");
    write_file(
        &host_home.join("meiva.token"),
        format!("{TEST_TOKEN}\n").as_bytes(),
        0o600,
    );
    write_file(
        &host_home.join("host.json"),
        serde_json::to_string_pretty(&json!({
            "node": "demo",
            "cluster": "test",
            "port": 18281,
            "deploy": {
                "python_bin": "/opt/toolchain/bin/python3.12",
                "uv_bin": "/opt/toolchain/bin/uv",
                "host_label": "meiva.host.demo",
                "min_free_mb": 128,
                "host": {"browser_session_db": host_home.join("state/sessions.sqlite3").display().to_string()}
            }
        }))
        .expect("json")
        .as_bytes(),
        0o600,
    );
    let layout = HostLayout::new(host_home.clone());
    let rel_a = layout.releases_dir().join(REL_A);
    let rel_b = layout.releases_dir().join(REL_B);
    write_file(
        &rel_a.join(RELEASE_RECORD),
        release_record_json(SHA_A).as_bytes(),
        0o644,
    );
    write_file(
        &rel_b.join(RELEASE_RECORD),
        release_record_json(SHA_B).as_bytes(),
        0o644,
    );
    atomic_symlink(&layout.current_link(), &rel_a).expect("current -> A");
    let resolved_host = fs::canonicalize(&host_home).expect("canon host");
    let node_entry = resolved_host
        .join("bin/node_entry.py")
        .display()
        .to_string();
    write_plist(
        &agents_dir.join("meiva.host.demo.plist"),
        "meiva.host.demo",
        &[
            "/opt/toolchain/bin/python3.12",
            &node_entry,
            "--home",
            &resolved_host.display().to_string(),
        ],
    );

    let bin = env!("CARGO_BIN_EXE_meiva-host-root");
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("free port");
    let port = listener.local_addr().expect("addr").port();
    drop(listener);

    let mut child = std::process::Command::new(bin)
        .args([
            "--host-home",
            &host_home.display().to_string(),
            "--user-home",
            &user_home.display().to_string(),
            "--agents-dir",
            &agents_dir.display().to_string(),
            "--host",
            "127.0.0.1",
            "--port",
            &port.to_string(),
            "--supervisor",
            "fake",
        ])
        .spawn()
        .expect("spawn daemon");
    let auth = format!("Bearer {TEST_TOKEN}");

    let mut ready = false;
    for _ in 0..100 {
        if let Ok(s) = TcpStream::connect(("127.0.0.1", port)) {
            drop(s.set_read_timeout(Some(Duration::from_millis(200))));
            ready = true;
            break;
        }
        thread::sleep(Duration::from_millis(25));
    }
    assert!(ready, "daemon did not bind");

    // Startup captured root_sha from `<host_home>/current/.meiva-release.json`.
    let (code, body) = http_call(
        port,
        "GET",
        ROOT_STATUS_PATH,
        &[("Authorization", &auth)],
        &[],
    );
    assert_eq!(code, 200, "{body}");
    let status: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(status["root_sha"], SHA_A);

    // Failed activate does not exit.
    let (code, _) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        br#"{"release_id":"rel-missing"}"#,
    );
    assert_eq!(code, 500);
    thread::sleep(Duration::from_millis(120));
    assert!(child.try_wait().expect("try_wait").is_none());

    // Same-commit activate does not exit.
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        format!(r#"{{"release_id":"{REL_A}","include_bridges":false,"force":true}}"#).as_bytes(),
    );
    assert_eq!(code, 200, "{body}");
    thread::sleep(Duration::from_millis(120));
    assert!(child.try_wait().expect("try_wait").is_none());

    // Different-commit activate returns 200 OK first, then exits cleanly with status 0.
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        format!(r#"{{"release_id":"{REL_B}","include_bridges":false,"force":true}}"#).as_bytes(),
    );
    assert_eq!(code, 200, "{body}");
    let mut exited = None;
    for _ in 0..100 {
        if let Some(st) = child.try_wait().expect("try_wait") {
            exited = Some(st);
            break;
        }
        thread::sleep(Duration::from_millis(25));
    }
    assert_eq!(exited.and_then(|s| s.code()), Some(0));
}

struct RecordingHelperConverger {
    supervisor: Arc<FakeSupervisor>,
    events: Arc<Mutex<Vec<String>>>,
    error: Mutex<Option<String>>,
}

impl PermissionsHelperConverger for RecordingHelperConverger {
    fn converge(
        &self,
        _release_dir: &Path,
        _config: &meiva_host_root::config::RootConfig,
    ) -> Result<(), String> {
        let mut ev = self.events.lock().expect("events lock");
        ev.extend(self.supervisor.calls());
        ev.push("permissions-helper".to_owned());
        match self.error.lock().expect("error lock").clone() {
            Some(err) => Err(err),
            None => Ok(()),
        }
    }
}

fn helper_order_runtime(
    prefix: &[&str],
    error: Option<String>,
) -> (TempDir, Arc<RootRuntime>, Arc<RecordingHelperConverger>) {
    let tmp = TempDir::new("helper-order");
    let user_home = tmp.path.join("user");
    let host_home = tmp.path.join("host");
    let agents_dir = user_home.join("Library").join("LaunchAgents");
    fs::create_dir_all(&agents_dir).expect("agents dir");
    fs::create_dir_all(&host_home).expect("host dir");
    write_file(
        &host_home.join("meiva.token"),
        format!("{TEST_TOKEN}\n").as_bytes(),
        0o600,
    );
    write_file(
        &host_home.join("host.json"),
        serde_json::to_string_pretty(&json!({
            "node": "demo",
            "cluster": "test",
            "port": 18281,
            "deploy": {
                "python_bin": "/opt/toolchain/bin/python3.12",
                "uv_bin": "/opt/toolchain/bin/uv",
                "host_label": "meiva.host.demo",
                "web_label": "meiva.web.demo",
                "browser_port": 8280,
                "web_port": 8290,
                "root_port": 18283,
                "min_free_mb": 128,
                "host": {"browser_session_db": host_home.join("state/sessions.sqlite3").display().to_string()}
            }
        }))
        .expect("json")
        .as_bytes(),
        0o600,
    );
    let layout = HostLayout::new(host_home.clone());
    let rel_a = layout.releases_dir().join(REL_A);
    let rel_b = layout.releases_dir().join(REL_B);
    write_file(
        &rel_a.join(RELEASE_RECORD),
        release_record_json(SHA_A).as_bytes(),
        0o644,
    );
    write_file(
        &rel_b.join(RELEASE_RECORD),
        release_record_json(SHA_B).as_bytes(),
        0o644,
    );
    atomic_symlink(&layout.current_link(), &rel_a).expect("current -> A");

    let resolved_host = fs::canonicalize(&host_home).expect("canon host");
    let host_str = resolved_host.display().to_string();
    let node_entry = resolved_host
        .join("bin/node_entry.py")
        .display()
        .to_string();
    let web_entry = resolved_host.join("bin/web_entry.py").display().to_string();
    write_plist(
        &agents_dir.join("meiva.host.demo.plist"),
        "meiva.host.demo",
        &[
            prefix,
            &[
                "/opt/toolchain/bin/python3.12",
                &node_entry,
                "--home",
                &host_str,
            ],
        ]
        .concat(),
    );
    write_plist(
        &agents_dir.join("meiva.host.demo.sidecar.computer-mcp.plist"),
        "meiva.host.demo.sidecar.computer-mcp",
        &[
            prefix,
            &[
                "/opt/toolchain/bin/python3.12",
                &node_entry,
                "--home",
                &host_str,
                "--module",
                "computer_mcp",
            ],
        ]
        .concat(),
    );
    write_plist(
        &agents_dir.join("meiva.web.demo.plist"),
        "meiva.web.demo",
        &[
            prefix,
            &[
                "/opt/toolchain/bin/python3.12",
                &web_entry,
                "--home",
                &host_str,
                "--port",
                "8290",
            ],
        ]
        .concat(),
    );

    let config = load_root_config(&host_home, &user_home, Some(agents_dir)).expect("cfg");
    let supervisor = Arc::new(FakeSupervisor::new(config.host_home.clone()));
    let _ = supervisor.seed_running("meiva.host.demo", Some(REL_A), vec![18281]);
    let _ = supervisor.seed_running("meiva.web.demo", Some(REL_A), vec![8290]);
    let events = Arc::new(Mutex::new(Vec::new()));
    let converger = Arc::new(RecordingHelperConverger {
        supervisor: supervisor.clone(),
        events: events.clone(),
        error: Mutex::new(error),
    });
    let runtime = Arc::new(RootRuntime {
        config: config.clone(),
        supervisor: supervisor.clone(),
        prober: Arc::new(FakeHostProber::new(config.host_home.clone())),
        clock: Arc::new(FakeClock::new()),
        stage_builder: Arc::new(FakeStageBuilder),
        unit_renderer: Arc::new(FakeUnitRenderer),
        helper_converger: converger.clone(),
        uid: 501,
        root_pid: std::process::id(),
        root_sha: Some(SHA_A.to_owned()),
        op_delay: Duration::ZERO,
    });
    (tmp, runtime, converger)
}

#[test]
fn activate_and_start_converge_helper_after_host_before_sidecars_and_degrade_on_error() {
    let (_tmp, runtime, converger) = helper_order_runtime(&[], Some("codesign denied".to_owned()));
    let supervisor = &converger.supervisor;
    let events = &converger.events;
    let server = RootServer::bind("127.0.0.1:0", runtime, 256 * 1024).expect("bind");
    let port = server.port();
    let auth = format!("Bearer {TEST_TOKEN}");

    // Activate with failing helper: non-fatal, recorded in `degraded`, runs after host and before sidecars.
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &[("Authorization", &auth)],
        format!(r#"{{"release_id":"{REL_B}","include_bridges":false,"force":true}}"#).as_bytes(),
    );
    assert_eq!(code, 200, "{body}");
    let act: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(act["ok"], true);
    assert_eq!(
        act["degraded"],
        json!(["permissions-helper: codesign denied"])
    );
    assert_eq!(
        act["restarted_services"],
        json!(["host", "web", "computer-mcp"])
    );
    let snapshot = events.lock().expect("events").clone();
    assert!(snapshot.iter().any(|c| c == "reload:meiva.host.demo"));
    assert!(!snapshot
        .iter()
        .any(|c| c == "reload:meiva.host.demo.sidecar.computer-mcp"));
    assert!(!snapshot.iter().any(|c| c == "reload:meiva.web.demo"));
    assert_eq!(
        snapshot.last().map(String::as_str),
        Some("permissions-helper")
    );

    // Stop then start with failing helper: still non-fatal and ordered between host and computer-mcp.
    let (code, _) = http_call(
        port,
        "POST",
        ROOT_STOP_PATH,
        &[("Authorization", &auth)],
        br#"{"drain_timeout_s":0.0}"#,
    );
    assert_eq!(code, 200);
    events.lock().expect("events").clear();
    let prior_calls = supervisor.calls().len();
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_START_PATH,
        &[("Authorization", &auth)],
        b"{}",
    );
    assert_eq!(code, 200, "{body}");
    let start_reply: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(start_reply["ok"], true);
    assert_eq!(
        start_reply["degraded"],
        json!(["permissions-helper: codesign denied"])
    );
    let delta: Vec<String> = events
        .lock()
        .expect("events")
        .iter()
        .skip(prior_calls)
        .cloned()
        .collect();
    assert!(delta.iter().any(|c| c == "reload:meiva.host.demo"));
    assert!(!delta
        .iter()
        .any(|c| c == "reload:meiva.host.demo.sidecar.computer-mcp"));
    assert!(!delta.iter().any(|c| c == "reload:meiva.web.demo"));
    assert_eq!(delta.last().map(String::as_str), Some("permissions-helper"));

    // Stop then start with succeeding helper: no degraded entry.
    *converger.error.lock().expect("error") = None;
    let (code, _) = http_call(
        port,
        "POST",
        ROOT_STOP_PATH,
        &[("Authorization", &auth)],
        br#"{"drain_timeout_s":0.0}"#,
    );
    assert_eq!(code, 200);
    let (code, body) = http_call(
        port,
        "POST",
        ROOT_START_PATH,
        &[("Authorization", &auth)],
        b"{}",
    );
    assert_eq!(code, 200, "{body}");
    let ok_reply: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(ok_reply["ok"], true);
    assert!(ok_reply.get("degraded").is_none());

    server.shutdown();
}

#[test]
fn wrapped_activation_and_start_converge_before_host_startup() {
    let prefix = [
        "/test/MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper",
        "--run",
        "--",
    ];
    let (_tmp, runtime, converger) = helper_order_runtime(&prefix, None);
    let bridge_label = "meiva.bridge.sample";
    let bridge = runtime
        .config
        .agents_dir
        .join(format!("{bridge_label}.plist"));
    write_plist(
        &bridge,
        bridge_label,
        &["/old/python", "-m", "mmhr.external_bridge"],
    );
    let bridge_python = bridge_release_python(&runtime.config.meiva_home, REL_B).expect("path");
    write_file(&bridge_python, b"#!/bin/sh\n", 0o700);
    let bridge_site = bridge_python
        .ancestors()
        .nth(2)
        .expect("venv")
        .join("lib/python3.12/site-packages/mmhr");
    fs::create_dir_all(bridge_site).expect("install target package");
    let server = RootServer::bind("127.0.0.1:0", runtime, 256 * 1024).expect("bind");
    let port = server.port();
    let auth = format!("Bearer {TEST_TOKEN}");
    let headers = [("Authorization", auth.as_str())];

    let (code, body) = http_call(
        port,
        "POST",
        ROOT_ACTIVATE_PATH,
        &headers,
        format!(r#"{{"release_id":"{REL_B}","include_bridges":true,"force":true}}"#).as_bytes(),
    );
    assert_eq!(code, 200, "{body}");
    let reply: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(reply["ok"], true);
    assert_eq!(reply["restarted_bridges"], json!([bridge_label]));
    let bridges = discover_bridges(bridge.parent().expect("agents dir"));
    let expected = [
        prefix.as_slice(),
        &[
            bridge_python.to_str().expect("python path"),
            "-m",
            "mmhr.external_bridge",
        ],
    ]
    .concat();
    assert_eq!(bridges.units[0].program_arguments, expected);
    let events = converger.events.lock().expect("events").clone();
    assert!(events.iter().any(|event| event == "stop:meiva.host.demo"));
    assert!(!events.iter().any(|event| event.starts_with("reload:")));
    assert_eq!(
        events.last().map(String::as_str),
        Some("permissions-helper")
    );
    assert!(converger
        .supervisor
        .calls()
        .iter()
        .any(|call| call == "reload:meiva.host.demo"));

    let (code, _) = http_call(
        port,
        "POST",
        ROOT_STOP_PATH,
        &headers,
        br#"{"drain_timeout_s":0}"#,
    );
    assert_eq!(code, 200);
    converger.events.lock().expect("events").clear();
    let prior_calls = converger.supervisor.calls().len();
    let (code, body) = http_call(port, "POST", ROOT_START_PATH, &headers, b"{}");
    assert_eq!(code, 200, "{body}");
    let reply: Value = serde_json::from_str(&body).expect("json");
    assert_eq!(reply["ok"], true);
    assert_eq!(
        &converger.events.lock().expect("events")[prior_calls..],
        &["permissions-helper"]
    );
    server.shutdown();
}
