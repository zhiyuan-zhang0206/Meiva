//! Adversarial red-team and proptest hardening suite for `meiva-host-root`.

use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::net::TcpStream;
use std::os::unix::fs::{symlink, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use flate2::write::GzEncoder;
use flate2::Compression;
use meiva_host_root::archive::{
    extract_release_archive, safe_extract_tar_gz, safe_extract_tar_gz_with_limit,
};
use meiva_host_root::config::load_root_config;
use meiva_host_root::fs_ops::{atomic_symlink, HostLayout};
use meiva_host_root::host_units::{FakeUnitRenderer, NoopPermissionsHelperConverger};
use meiva_host_root::lifecycle::{Clock, FakeHostProber, RootRuntime};
use meiva_host_root::server::RootServer;
use meiva_host_root::stage_builder::{FakeStageBuilder, StageBuilder, SubprocessStageBuilder};
use meiva_host_root::supervisor::FakeSupervisor;
use meiva_host_root::wire::{
    RELEASE_RECORD, RELEASE_SCHEMA, ROOT_RELEASE_ID_HEADER, ROOT_RELEASE_SHA_HEADER,
    ROOT_STAGE_PATH, ROOT_STATUS_PATH,
};
use proptest::prelude::*;
use serde_json::json;
use tar::{Builder, EntryType, Header};

const TEST_TOKEN: &str = "adversarial-bearer-token-0123456789abcdef";
const SHA_B: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const REL_A: &str = "rel-aaaaaaaaaa";
const REL_B: &str = "rel-bbbbbbbbbb";
const SHA_A: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

static SEQ: AtomicU64 = AtomicU64::new(0);

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(label: &str) -> Self {
        let id = SEQ.fetch_add(1, Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!(
            "meiva-root-adv-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).expect("mkdir");
        Self { path }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

struct StaticClock;
impl Clock for StaticClock {
    fn now_utc(&self) -> SystemTime {
        UNIX_EPOCH + Duration::from_secs(1_798_000_000)
    }
    fn monotonic_s(&self) -> f64 {
        0.0
    }
    fn sleep(&self, d: Duration) {
        thread::sleep(d);
    }
}

fn write_file(path: &Path, content: &[u8], mode: u32) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).expect("mkdir parent");
    }
    let mut f = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .open(path)
        .expect("create file");
    f.write_all(content).expect("write");
    drop(f);
    fs::set_permissions(path, fs::Permissions::from_mode(mode)).expect("chmod");
}

fn push_tar_header(out: &mut Vec<u8>, name: &[u8], etype: u8, size: usize, linkname: &[u8]) {
    let mut hdr = [0u8; 512];
    let nlen = name.len().min(100);
    hdr[..nlen].copy_from_slice(&name[..nlen]);
    hdr[100..108].copy_from_slice(b"0000644\0");
    hdr[108..116].copy_from_slice(b"0000000\0");
    hdr[116..124].copy_from_slice(b"0000000\0");
    let size_oct = format!("{size:011o}\0");
    hdr[124..136].copy_from_slice(size_oct.as_bytes());
    hdr[136..148].copy_from_slice(b"00000000000\0");
    hdr[148..156].copy_from_slice(b"        ");
    hdr[156] = etype;
    let llen = linkname.len().min(100);
    hdr[157..157 + llen].copy_from_slice(&linkname[..llen]);
    hdr[257..263].copy_from_slice(b"ustar\0");
    hdr[263..265].copy_from_slice(b"00");
    let sum: u32 = hdr.iter().map(|&b| u32::from(b)).sum();
    let sum_oct = format!("{sum:06o}\0 ");
    hdr[148..156].copy_from_slice(sum_oct.as_bytes());
    out.extend_from_slice(&hdr);
}

fn push_tar_data(out: &mut Vec<u8>, data: &[u8]) {
    out.extend_from_slice(data);
    let pad = (512 - (data.len() % 512)) % 512;
    out.resize(out.len() + pad, 0);
}

fn gzip_bytes(raw_tar: &[u8]) -> Vec<u8> {
    let mut enc = GzEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(raw_tar).expect("gz write");
    enc.finish().expect("gz finish")
}

fn pax_record(key: &str, value: &str) -> Vec<u8> {
    let body = format!(" {key}={value}\n");
    let mut len = body.len() + 1;
    loop {
        let candidate = format!("{len}{body}");
        if candidate.len() == len {
            return candidate.into_bytes();
        }
        len = candidate.len();
    }
}

fn build_pax_override_archive(pax_key: &str, pax_val: &str, etype: u8) -> Vec<u8> {
    let mut tar = Vec::new();
    let rec = pax_record(pax_key, pax_val);
    push_tar_header(&mut tar, b"PaxHeader/entry", b'x', rec.len(), b"");
    push_tar_data(&mut tar, &rec);
    if etype == b'2' {
        push_tar_header(&mut tar, b"safe_link", etype, 0, b"safe_target");
    } else {
        let body = b"pwned";
        push_tar_header(&mut tar, b"safe.txt", etype, body.len(), b"");
        push_tar_data(&mut tar, body);
    }
    tar.resize(tar.len() + 1024, 0);
    gzip_bytes(&tar)
}

fn build_gnu_long_archive(long_kind: u8, long_val: &str, etype: u8) -> Vec<u8> {
    let mut tar = Vec::new();
    let mut val = long_val.as_bytes().to_vec();
    val.push(0);
    push_tar_header(&mut tar, b"././@LongLink", long_kind, val.len(), b"");
    push_tar_data(&mut tar, &val);
    if etype == b'2' {
        push_tar_header(&mut tar, b"safe_link", etype, 0, b"placeholder");
    } else {
        let body = b"pwned";
        push_tar_header(&mut tar, b"safe.txt", etype, body.len(), b"");
        push_tar_data(&mut tar, body);
    }
    tar.resize(tar.len() + 1024, 0);
    gzip_bytes(&tar)
}

fn build_raw_entries_archive(entries: &[(&str, u8, &[u8], &str)]) -> Vec<u8> {
    let mut tar = Vec::new();
    for (name, etype, body, link) in entries {
        push_tar_header(
            &mut tar,
            name.as_bytes(),
            *etype,
            body.len(),
            link.as_bytes(),
        );
        if !body.is_empty() {
            push_tar_data(&mut tar, body);
        }
    }
    tar.resize(tar.len() + 1024, 0);
    gzip_bytes(&tar)
}

fn start_server(label: &str) -> (TempDir, PathBuf, RootServer) {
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
            "python_bin": "/opt/toolchain/bin/interpreter",
            "host_label": "meiva.host.demo",
            "min_free_mb": 128
        }
    });
    write_file(
        &host_home.join("host.json"),
        serde_json::to_string(&host_json).expect("json").as_bytes(),
        0o600,
    );
    let layout = HostLayout::new(host_home.clone());
    let rel_a = layout.releases_dir().join(REL_A);
    write_file(
        &rel_a.join(RELEASE_RECORD),
        serde_json::to_string(&json!({
            "schema": RELEASE_SCHEMA,
            "commit": SHA_A,
            "code_version": 1,
            "committed_at": "2026-12-25T08:00:00Z"
        }))
        .expect("json")
        .as_bytes(),
        0o644,
    );
    atomic_symlink(&layout.current_link(), &rel_a).expect("current symlink");
    let config = load_root_config(&host_home, &user_home, Some(agents_dir)).expect("cfg");
    let runtime = Arc::new(RootRuntime {
        config: config.clone(),
        supervisor: Arc::new(FakeSupervisor::new(config.host_home.clone())),
        prober: Arc::new(FakeHostProber::new(config.host_home.clone())),
        clock: Arc::new(StaticClock),
        stage_builder: Arc::new(FakeStageBuilder),
        unit_renderer: Arc::new(FakeUnitRenderer),
        helper_converger: Arc::new(NoopPermissionsHelperConverger),
        uid: 501,
        root_pid: std::process::id(),
        root_sha: Some(SHA_A.to_owned()),
        op_delay: Duration::ZERO,
    });
    let server = RootServer::bind("127.0.0.1:0", runtime, 2 * 1024 * 1024).expect("bind");
    (tmp, config.host_home, server)
}

fn send_raw_http(port: u16, payload: &[u8], byte_by_byte: bool) -> (u16, String) {
    let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect");
    stream
        .set_read_timeout(Some(Duration::from_secs(5)))
        .expect("timeout");
    if byte_by_byte {
        for chunk in payload.chunks(1) {
            stream.write_all(chunk).expect("write byte");
            stream.flush().expect("flush");
            thread::sleep(Duration::from_millis(1));
        }
    } else {
        stream.write_all(payload).expect("write");
        stream.flush().expect("flush");
    }
    let mut resp = Vec::new();
    let _ = stream.read_to_end(&mut resp);
    let text = String::from_utf8_lossy(&resp).into_owned();
    let status = text
        .lines()
        .next()
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|s| s.parse::<u16>().ok())
        .unwrap_or(0);
    (status, text)
}

#[test]
fn tar_red_team_rejects_all_escapes_special_files_duplicates_and_bombs() {
    let (_tmp, _host_home, server) = start_server("tar-redteam");
    let port = server.port();

    let attacks: Vec<(&str, Vec<u8>)> = vec![
        (
            "dotdot",
            build_raw_entries_archive(&[("../escape.txt", b'0', b"x", "")]),
        ),
        (
            "abs-path",
            build_raw_entries_archive(&[("/etc/passwd", b'0', b"x", "")]),
        ),
        (
            "backslash",
            build_raw_entries_archive(&[(r"a\..\escape.txt", b'0', b"x", "")]),
        ),
        (
            "pax-path-traversal",
            build_pax_override_archive("path", "../pax_escape.txt", b'0'),
        ),
        (
            "pax-path-absolute",
            build_pax_override_archive("path", "/tmp/pax_abs", b'0'),
        ),
        (
            "pax-linkpath-escape",
            build_pax_override_archive("linkpath", "../../etc/passwd", b'2'),
        ),
        (
            "gnu-longname-traversal",
            build_gnu_long_archive(b'L', &format!("{}/../../escape.txt", "a".repeat(120)), b'0'),
        ),
        (
            "gnu-longlink-escape",
            build_gnu_long_archive(b'K', &format!("../../{}/etc/passwd", "x".repeat(120)), b'2'),
        ),
        (
            "symlink-then-write-through",
            build_raw_entries_archive(&[
                ("a/b", b'2', b"", ".."),
                ("a/b/pwned.txt", b'0', b"evil", ""),
            ]),
        ),
        (
            "chained-symlink-escape",
            build_raw_entries_archive(&[
                ("a/b", b'2', b"", ".."),
                ("a/b/c", b'2', b"", "../../outside"),
            ]),
        ),
        (
            "hardlink-escape",
            build_raw_entries_archive(&[("h", b'1', b"", "../outside")]),
        ),
        (
            "hardlink-to-symlink",
            build_raw_entries_archive(&[("s", b'2', b"", "target"), ("h", b'1', b"", "s")]),
        ),
        (
            "hardlink-forward-missing",
            build_raw_entries_archive(&[("h", b'1', b"", "later.txt")]),
        ),
        (
            "fifo",
            build_raw_entries_archive(&[("pipe", b'6', b"", "")]),
        ),
        (
            "char-dev",
            build_raw_entries_archive(&[("cdev", b'3', b"", "")]),
        ),
        (
            "block-dev",
            build_raw_entries_archive(&[("bdev", b'4', b"", "")]),
        ),
        (
            "socket-type",
            build_raw_entries_archive(&[("sock", b's', b"", "")]),
        ),
        (
            "duplicate-exact",
            build_raw_entries_archive(&[
                ("dup.txt", b'0', b"first", ""),
                ("dup.txt", b'0', b"second", ""),
            ]),
        ),
        (
            "duplicate-normalized",
            build_raw_entries_archive(&[
                ("./dup.txt", b'0', b"first", ""),
                ("dup.txt", b'0', b"second", ""),
            ]),
        ),
    ];

    for (name, archive) in &attacks {
        let req = format!(
            "POST {ROOT_STAGE_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\n{ROOT_RELEASE_ID_HEADER}: {REL_B}\r\n{ROOT_RELEASE_SHA_HEADER}: {SHA_B}\r\nContent-Length: {}\r\n\r\n",
            archive.len()
        );
        let mut payload = req.into_bytes();
        payload.extend_from_slice(archive);
        let (code, body) = send_raw_http(port, &payload, false);
        assert_eq!(code, 400, "attack={name} body={body}");
    }

    // Build a real >512 MiB gzip bomb (compresses 513 MiB of zeros into ~500 KiB).
    let bomb_dir = TempDir::new("gz-bomb");
    let bomb_path = bomb_dir.path.join("bomb.tar.gz");
    {
        let mut gz = GzEncoder::new(Vec::new(), Compression::best());
        let mut hdr = [0u8; 512];
        let name_b = b"big.bin";
        hdr[..name_b.len()].copy_from_slice(name_b);
        hdr[100..108].copy_from_slice(b"0000644\0");
        hdr[108..116].copy_from_slice(b"0000000\0");
        hdr[116..124].copy_from_slice(b"0000000\0");
        let total: usize = 513 * 1024 * 1024;
        hdr[124..136].copy_from_slice(format!("{total:011o}\0").as_bytes());
        hdr[136..148].copy_from_slice(b"00000000000\0");
        hdr[148..156].copy_from_slice(b"        ");
        hdr[156] = b'0';
        hdr[257..263].copy_from_slice(b"ustar\0");
        hdr[263..265].copy_from_slice(b"00");
        let sum: u32 = hdr.iter().map(|&b| u32::from(b)).sum();
        hdr[148..156].copy_from_slice(format!("{sum:06o}\0 ").as_bytes());
        gz.write_all(&hdr).expect("hdr");
        let zeros = vec![0u8; 1024 * 1024];
        for _ in 0..513 {
            gz.write_all(&zeros).expect("zeros");
        }
        gz.write_all(&[0u8; 1024]).expect("eof");
        let bytes = gz.finish().expect("finish");
        assert!(
            bytes.len() < 2 * 1024 * 1024,
            "bomb should stay tiny compressed, got {}",
            bytes.len()
        );
        fs::write(&bomb_path, &bytes).expect("write bomb");
    }
    let out_dir = bomb_dir.path.join("out");
    let err = safe_extract_tar_gz(&bomb_path, &out_dir).expect_err("513 MiB bomb must fail");
    assert!(err.contains("exceeds"), "err={err}");
    assert!(!out_dir.join("big.bin").exists());

    // Also test a bomb with huge trailing compressed zeros (catches bombs even when tar headers lie).
    let tail_bomb_path = bomb_dir.path.join("tail-bomb.tar.gz");
    {
        let mut gz = GzEncoder::new(Vec::new(), Compression::best());
        let zeros = vec![0u8; 64 * 1024];
        for _ in 0..32 {
            gz.write_all(&zeros).expect("tail zeros");
        }
        let bytes = gz.finish().expect("finish");
        fs::write(&tail_bomb_path, &bytes).expect("write tail bomb");
    }
    let tail_out = bomb_dir.path.join("tail-out");
    let err = meiva_host_root::archive::safe_extract_tar_gz_with_limit(
        &tail_bomb_path,
        &tail_out,
        1024 * 1024,
    )
    .expect_err("trailing decompression bomb must fail");
    assert!(err.contains("exceeds"), "err={err}");

    // Also confirm the bomb fails closed over HTTP with 400.
    let bomb_bytes = fs::read(&bomb_path).expect("read bomb");
    let req = format!(
        "POST {ROOT_STAGE_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\n{ROOT_RELEASE_ID_HEADER}: {REL_B}\r\n{ROOT_RELEASE_SHA_HEADER}: {SHA_B}\r\nContent-Length: {}\r\n\r\n",
        bomb_bytes.len()
    );
    let mut payload = req.into_bytes();
    payload.extend_from_slice(&bomb_bytes);
    let (code, body) = send_raw_http(port, &payload, false);
    assert_eq!(code, 400, "bomb http body={body}");

    server.shutdown();
}

#[test]
fn http_parser_and_auth_red_team() {
    let (_tmp, host_home, server) = start_server("http-redteam");
    let port = server.port();

    // Slow/split headers (1 byte at a time) still succeed.
    let slow_ok = format!(
        "GET {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\n\r\n"
    );
    let (code, _) = send_raw_http(port, slow_ok.as_bytes(), true);
    assert_eq!(code, 200);

    // Request smuggling / invalid Content-Length / unsupported Transfer-Encoding -> 400.
    for bad_req in [
        format!(
            "POST {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\nContent-Length: 0\r\nContent-Length: 0\r\n\r\n"
        ),
        format!(
            "POST {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\nContent-Length: -1\r\n\r\n"
        ),
        format!(
            "POST {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\nContent-Length: +5\r\n\r\nhello"
        ),
        format!(
            "POST {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\nContent-Length: 999999999999999999999999999\r\n\r\n"
        ),
        format!(
            "POST {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
        ),
        format!(
            "POST {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\nTransfer-Encoding: gzip\r\n\r\n"
        ),
        format!(
            "POST {ROOT_STAGE_PATH}?include_bridges=true&include_bridges=false HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\n{ROOT_RELEASE_ID_HEADER}: {REL_B}\r\n{ROOT_RELEASE_SHA_HEADER}: {SHA_B}\r\nContent-Length: 0\r\n\r\n"
        ),
    ] {
        let (code, body) = send_raw_http(port, bad_req.as_bytes(), false);
        assert_eq!(code, 400, "req={bad_req:?} resp={body}");
    }

    // Duplicate / malformed Authorization -> 401.
    for bad_auth in [
        format!(
            "GET {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer {TEST_TOKEN}\r\nAuthorization: Bearer wrong\r\n\r\n"
        ),
        format!(
            "GET {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: bearer {TEST_TOKEN}\r\n\r\n"
        ),
        format!(
            "GET {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Basic abc\r\n\r\n"
        ),
        format!(
            "GET {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer\r\n\r\n"
        ),
    ] {
        let (code, body) = send_raw_http(port, bad_auth.as_bytes(), false);
        assert_eq!(code, 401, "resp={body}");
    }

    // Non-ASCII Authorization header must fail cleanly without crashing the server.
    let mut non_ascii = format!(
        "GET {ROOT_STATUS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nAuthorization: Bearer "
    )
    .into_bytes();
    non_ascii.extend_from_slice(&[0xc3, 0xa9, 0xff, 0xfe]);
    non_ascii.extend_from_slice(b"\r\n\r\n");
    let (code, _) = send_raw_http(port, &non_ascii, false);
    assert!(
        code == 0 || code == 400 || code == 401,
        "unexpected code={code}"
    );

    // Server must still serve valid requests right afterward.
    let (code, _) = send_raw_http(port, slow_ok.as_bytes(), false);
    assert_eq!(code, 200);

    // Weak / short / invalid token file fails closed with 503.
    let tok_path = host_home.join("meiva.token");
    write_file(&tok_path, b"too-short\n", 0o600);
    let (code, _) = send_raw_http(port, slow_ok.as_bytes(), false);
    assert_eq!(code, 503);

    // Symlinked token file fails closed with 503.
    let real_tok = host_home.join("real.token");
    write_file(&real_tok, format!("{TEST_TOKEN}\n").as_bytes(), 0o600);
    fs::remove_file(&tok_path).expect("rm");
    symlink(&real_tok, &tok_path).expect("symlink");
    let (code, _) = send_raw_http(port, slow_ok.as_bytes(), false);
    assert_eq!(code, 503);

    server.shutdown();
}

#[test]
fn subprocess_stage_builder_handles_heavy_interleaving_bad_utf8_fake_json_and_pgid_kill() {
    let tmp = TempDir::new("stage-adv");
    let host_home = tmp.path.join("host");
    write_file(
        &host_home.join("host.json"),
        serde_json::to_string(&json!({
            "node": "demo",
            "port": 18281,
            "deploy": {
                "python_bin": "/opt/toolchain/bin/interpreter",
                "host_label": "meiva.host.demo"
            }
        }))
        .expect("json")
        .as_bytes(),
        0o600,
    );
    let cfg = load_root_config(&host_home, &tmp.path, None).expect("cfg");

    // 1. >1 MiB simultaneously on stdout and stderr (zero pipe deadlock).
    let heavy = tmp.path.join("heavy.sh");
    write_file(
        &heavy,
        br#"#!/bin/sh
python3 -c '
import sys
chunk_o = b"O" * 8192
chunk_e = b"E" * 8192
for _ in range(150):
    sys.stdout.buffer.write(chunk_o); sys.stdout.buffer.flush()
    sys.stderr.buffer.write(chunk_e); sys.stderr.buffer.flush()
sys.stdout.buffer.write(b"\n{\"staged_bridges\":[\"ok\"],\"prune\":{\"status\":\"ok\",\"removed\":{}},\"prune_s\":0.01}\n")
sys.stdout.buffer.flush()
'
"#,
        0o755,
    );
    let got = SubprocessStageBuilder::new(Some(heavy), Duration::from_secs(10))
        .build(&tmp.path, REL_B, SHA_B, false, &[], &cfg)
        .expect("heavy interleaving must not deadlock");
    assert_eq!(got.staged_bridges, vec!["ok"]);
    assert_eq!(got.prune.expect("prune").status, "ok");

    // 2. Invalid UTF-8 on stderr + fake valid JSON before nonzero exit.
    let fake_json = tmp.path.join("fake-json.sh");
    write_file(
        &fake_json,
        br#"#!/bin/sh
printf '{"staged_bridges":["fake"],"prune":{"status":"ok","removed":{}},"prune_s":0.0}\n'
printf '\377\376\200invalid-utf8\n' >&2
exit 9
"#,
        0o755,
    );
    let err = SubprocessStageBuilder::new(Some(fake_json), Duration::from_secs(5))
        .build(&tmp.path, REL_B, SHA_B, false, &[], &cfg)
        .expect_err("nonzero exit must fail even after valid JSON");
    assert!(err.contains("exit code 9"), "err={err}");

    // 3. Timeout kills entire process group so grandchild holding stdout open cannot hang join().
    let pid_file = tmp.path.join("grandchild.pid");
    let orphan_script = tmp.path.join("orphan.sh");
    write_file(
        &orphan_script,
        format!(
            "#!/bin/sh\nsleep 30 &\necho $! > {}\nwait\n",
            pid_file.display()
        )
        .as_bytes(),
        0o755,
    );
    let start = Instant::now();
    let err = SubprocessStageBuilder::new(Some(orphan_script), Duration::from_millis(250))
        .build(&tmp.path, REL_B, SHA_B, false, &[], &cfg)
        .expect_err("orphan timeout must fail");
    assert!(err.contains("timed out"), "err={err}");
    assert!(
        start.elapsed() < Duration::from_secs(5),
        "join hung waiting for grandchild pipe: {:?}",
        start.elapsed()
    );
    if let Ok(raw_pid) = fs::read_to_string(&pid_file) {
        if let Ok(gc_pid) = raw_pid.trim().parse::<libc::pid_t>() {
            thread::sleep(Duration::from_millis(50));
            let alive = unsafe { libc::kill(gc_pid, 0) };
            assert_ne!(alive, 0, "grandchild {gc_pid} survived timeout kill");
        }
    }
}

#[test]
fn tar_extracts_real_git_archive_skipping_pax_global_header() {
    let tmp = TempDir::new("git-archive-pax");
    let repo = tmp.path.join("repo");
    fs::create_dir_all(&repo).expect("mkdir repo");
    let run_git = |args: &[&str]| {
        let out = std::process::Command::new("git")
            .current_dir(&repo)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_AUTHOR_NAME", "Test")
            .env("GIT_AUTHOR_EMAIL", "test@example.com")
            .env("GIT_COMMITTER_NAME", "Test")
            .env("GIT_COMMITTER_EMAIL", "test@example.com")
            .args(args)
            .output()
            .expect("run git");
        assert!(
            out.status.success(),
            "git {:?} failed: {}",
            args,
            String::from_utf8_lossy(&out.stderr)
        );
        String::from_utf8_lossy(&out.stdout).trim().to_owned()
    };

    let _ = run_git(&["init", "-b", "main"]);
    write_file(
        &repo.join("pyproject.toml"),
        b"[project]\nname = \"demo\"\n",
        0o644,
    );
    write_file(&repo.join("pkg/mod.py"), b"VALUE = 42\n", 0o644);
    let _ = run_git(&["add", "."]);
    let _ = run_git(&["commit", "-m", "initial"]);
    let sha = run_git(&["rev-parse", "HEAD"]);

    let raw_tar = tmp.path.join("release.tar");
    let _ = run_git(&[
        "archive",
        "--format=tar",
        "--output",
        raw_tar.to_str().expect("utf8 path"),
        &sha,
    ]);
    let raw_bytes = fs::read(&raw_tar).expect("read raw tar");
    // Sanity check that git archive actually emitted a PAX global extended header (`g`).
    assert_eq!(
        raw_bytes[156], b'g',
        "expected git archive to emit XGlobalHeader"
    );

    let archive_gz = tmp.path.join("release.tar.gz");
    fs::write(&archive_gz, gzip_bytes(&raw_bytes)).expect("write tar.gz");

    let dest = tmp.path.join("extract");
    let root = extract_release_archive(&archive_gz, &dest).expect("extract git archive");
    assert_eq!(root, dest);
    assert_eq!(
        fs::read_to_string(dest.join("pkg/mod.py")).expect("read extracted file"),
        "VALUE = 42\n"
    );
    assert!(
        !dest.join("pax_global_header").exists(),
        "pax_global_header must never be written to disk"
    );
}

#[test]
fn tar_skips_pax_global_header_and_enforces_size_limit() {
    let tmp = TempDir::new("pax-global-limits");

    // Small XGlobalHeader (even with an unsafe header name) is skipped without extraction.
    let small_pax = pax_record("comment", SHA_A);
    let safe_gz = build_raw_entries_archive(&[
        ("../pax_global_header", b'g', &small_pax, ""),
        ("hello.txt", b'0', b"world", ""),
    ]);
    let safe_path = tmp.path.join("safe.tar.gz");
    fs::write(&safe_path, safe_gz).expect("write safe tar.gz");
    let safe_dest = tmp.path.join("safe-dest");
    safe_extract_tar_gz_with_limit(&safe_path, &safe_dest, 4096).expect("small XGlobalHeader ok");
    assert_eq!(
        fs::read_to_string(safe_dest.join("hello.txt")).expect("read hello.txt"),
        "world"
    );
    assert!(!safe_dest.join("pax_global_header").exists());
    assert!(!tmp.path.join("pax_global_header").exists());

    // Oversized XGlobalHeader must still be rejected by max_extracted_bytes.
    let huge_body = vec![b'a'; 2048];
    let huge_gz = build_raw_entries_archive(&[
        ("pax_global_header", b'g', &huge_body, ""),
        ("hello.txt", b'0', b"world", ""),
    ]);
    let huge_path = tmp.path.join("huge.tar.gz");
    fs::write(&huge_path, huge_gz).expect("write huge tar.gz");
    let huge_dest = tmp.path.join("huge-dest");
    let err = safe_extract_tar_gz_with_limit(&huge_path, &huge_dest, 1024)
        .expect_err("oversized XGlobalHeader must fail");
    assert!(err.contains("exceeds"), "err={err}");
    assert!(!huge_dest.join("hello.txt").exists());
    assert!(!huge_dest.join("pax_global_header").exists());
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(64))]

    #[test]
    fn proptest_tar_extraction_never_writes_outside_root(
        name in prop_oneof![
            "[a-z0-9_./\\\\-]{0,32}",
            Just("../escape".to_owned()),
            Just("a/../../escape".to_owned()),
            Just("/abs".to_owned()),
            Just("sub/ok.txt".to_owned()),
        ],
        link in prop_oneof![
            Just(None),
            Just(Some("../escape".to_owned())),
            Just(Some("/etc/passwd".to_owned())),
            Just(Some("ok.txt".to_owned())),
            Just(Some("..\\escape".to_owned())),
        ],
    ) {
        let tmp = TempDir::new("prop-tar");
        let dest = tmp.path.join("extract");
        let archive_path = tmp.path.join("in.tar.gz");
        let enc = GzEncoder::new(Vec::new(), Compression::fast());
        let mut builder = Builder::new(enc);
        let mut hdr = Header::new_gnu();
        if let Some(ref target) = link {
            hdr.set_entry_type(EntryType::Symlink);
            hdr.set_mode(0o777);
            hdr.set_size(0);
            if builder.append_link(&mut hdr, &name, target).is_err() {
                return Ok(());
            }
        } else {
            let body = b"data";
            hdr.set_entry_type(EntryType::Regular);
            hdr.set_mode(0o644);
            hdr.set_size(body.len() as u64);
            hdr.set_cksum();
            if builder.append_data(&mut hdr, &name, &body[..]).is_err() {
                return Ok(());
            }
        }
        let gz = builder.into_inner().unwrap().finish().unwrap();
        fs::write(&archive_path, gz).unwrap();

        let _ = safe_extract_tar_gz(&archive_path, &dest);
        // Only `in.tar.gz` and `extract` may exist in `tmp.path`.
        let mut entries: Vec<String> = fs::read_dir(&tmp.path)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        entries.sort();
        prop_assert_eq!(entries, vec!["extract", "in.tar.gz"]);
    }
}
