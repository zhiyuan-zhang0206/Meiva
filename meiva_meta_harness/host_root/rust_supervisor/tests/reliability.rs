//! What an operation does when a service, a child process, a request or the disk misbehaves.

use std::collections::BTreeSet;
use std::ffi::OsString;
use std::fs;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use flate2::write::GzEncoder;
use flate2::Compression;
use meiva_host_root::activate::activate_release;
use meiva_host_root::config::load_root_config;
use meiva_host_root::fs_ops::{atomic_symlink, HostLayout};
use meiva_host_root::host_units::{FakeUnitRenderer, NoopPermissionsHelperConverger};
use meiva_host_root::lifecycle::{
    stage_release, start_services, stop_services, Clock, FakeHostProber, HostProber, RootRuntime,
    StageError,
};
use meiva_host_root::server::RootServer;
use meiva_host_root::stage_builder::{FakeStageBuilder, StageBuilder, SubprocessStageBuilder};
use meiva_host_root::supervisor::{
    FakeSupervisor, ProcessStatus, ServiceRef, ServiceSupervisor, UnitSpec,
};
use meiva_host_root::wire::{
    HostHealth, HostQuiesceRequest, RootActivateRequest, RootLifecycleRequest, SideServiceHealth,
    RELEASE_RECORD, RELEASE_SCHEMA, ROOT_ACTIVATE_PATH, ROOT_RELEASE_ID_HEADER,
    ROOT_RELEASE_SHA_HEADER, ROOT_STAGE_PATH, ROOT_START_PATH, ROOT_STATUS_PATH, ROOT_STOP_PATH,
};
use serde_json::{json, Value};

const TOKEN: &str = "reliability-bearer-token-0123456789";
const SHA_A: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const SHA_B: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const REL_A: &str = "rel-aaaaaaaaaa";
const REL_B: &str = "rel-bbbbbbbbbb";
const HOST: &str = "meiva.host.demo";
const WEB: &str = "meiva.web.demo";
const SIDECAR: &str = "meiva.host.demo.sidecar.helper";
const BRIDGE: &str = "meiva.bridge.sample";

static SEQ: AtomicU64 = AtomicU64::new(0);

struct TempDir(PathBuf);

impl TempDir {
    fn new() -> Self {
        let id = SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("meiva-root-rel-{}-{id}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("temp dir");
        Self(fs::canonicalize(dir).expect("canonical temp dir"))
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[derive(Default)]
struct ManualClock(Mutex<Duration>);

impl Clock for ManualClock {
    fn now_utc(&self) -> SystemTime {
        UNIX_EPOCH + Duration::from_secs(1_798_000_000) + *self.0.lock().expect("clock")
    }
    fn monotonic_s(&self) -> f64 {
        self.0.lock().expect("clock").as_secs_f64()
    }
    fn sleep(&self, duration: Duration) {
        *self.0.lock().expect("clock") += duration;
    }
}

type Answer = Box<dyn Fn(HostHealth, f64) -> Option<HostHealth> + Send + Sync>;

/// The Host of the active release, whose answer `answer` changes by the time on the clock.
struct ScriptedProber {
    host: FakeHostProber,
    clock: Arc<ManualClock>,
    answer: Mutex<Answer>,
}

impl HostProber for ScriptedProber {
    fn probe_health(&self, port: u16, timeout: Duration) -> Option<HostHealth> {
        let health = self.host.probe_health(port, timeout)?;
        let now = self.clock.monotonic_s();
        (self
            .answer
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner))(health, now)
    }
    fn probe_url(&self, port: u16, path: &str, timeout: Duration) -> bool {
        self.host.probe_url(port, path, timeout)
    }
    fn post_quiesce(
        &self,
        port: u16,
        req: &HostQuiesceRequest,
        token: &str,
        timeout: Duration,
    ) -> Result<(u16, Vec<u8>), String> {
        self.host.post_quiesce(port, req, token, timeout)
    }
}

/// A supervisor under which the services in `dead` can be started, but end at once, and which
/// cannot tell whether those in `unknown` run.
struct Supervisor {
    fake: FakeSupervisor,
    dead: Mutex<BTreeSet<&'static str>>,
    unknown: Mutex<BTreeSet<&'static str>>,
}

impl ServiceSupervisor for Supervisor {
    fn start(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String> {
        self.fake.start(service, unit_path)
    }
    fn stop(&self, service: &ServiceRef) -> Result<(), String> {
        self.fake.stop(service)
    }
    fn reload(&self, unit: &UnitSpec) -> Result<Option<u32>, String> {
        self.fake.reload(unit)
    }
    fn status(&self, service: &ServiceRef) -> ProcessStatus {
        if self
            .dead
            .lock()
            .expect("dead")
            .contains(service.label.as_str())
        {
            return ProcessStatus::stopped();
        }
        if self
            .unknown
            .lock()
            .expect("unknown")
            .contains(service.label.as_str())
        {
            return ProcessStatus::unknown();
        }
        self.fake.status(service)
    }
    fn remove(&self, service: &ServiceRef, unit_path: Option<&Path>) -> Result<(), String> {
        self.fake.remove(service, unit_path)
    }
    fn process_release(&self, pid: u32, releases_dir: &Path) -> Option<String> {
        self.fake.process_release(pid, releases_dir)
    }
    fn loopback_ports(&self, pid: u32) -> Vec<u16> {
        self.fake.loopback_ports(pid)
    }
}

/// A host home with a Host, a web server, a sidecar and a bridge, all running release A.
struct Rig {
    rt: Arc<RootRuntime>,
    clock: Arc<ManualClock>,
    prober: Arc<ScriptedProber>,
    supervisor: Arc<Supervisor>,
    layout: HostLayout,
    tmp: TempDir,
}

fn write(path: &Path, content: impl AsRef<[u8]>, mode: u32) {
    fs::create_dir_all(path.parent().expect("parent")).expect("mkdir");
    fs::write(path, content).expect("write");
    fs::set_permissions(path, fs::Permissions::from_mode(mode)).expect("chmod");
}

fn record(sha: &str, committed_at: &str) -> String {
    json!({
        "schema": RELEASE_SCHEMA, "commit": sha, "code_version": 1, "committed_at": committed_at
    })
    .to_string()
}

fn write_plist(agents_dir: &Path, label: &str, args: &[&str]) {
    let args: String = args
        .iter()
        .map(|arg| format!("<string>{arg}</string>"))
        .collect();
    let xml = format!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<plist version=\"1.0\"><dict>\
         <key>Label</key><string>{label}</string>\
         <key>ProgramArguments</key><array>{args}</array></dict></plist>\n"
    );
    write(&agents_dir.join(format!("{label}.plist")), xml, 0o600);
}

impl Rig {
    fn new() -> Self {
        let tmp = TempDir::new();
        let (home, user) = (tmp.0.join("host"), tmp.0.join("user"));
        let agents = user.join("Library/LaunchAgents");
        let layout = HostLayout::new(home.clone());
        write(&home.join("meiva.token"), format!("{TOKEN}\n"), 0o600);
        for (release, sha) in [(REL_A, SHA_A), (REL_B, SHA_B)] {
            let dir = layout.releases_dir().join(release);
            write(
                &dir.join(RELEASE_RECORD),
                record(sha, "2026-12-25T08:00:00Z"),
                0o644,
            );
            let python = user.join(".meiva/bridge/releases").join(release);
            write(&python.join(".venv/bin/python"), "", 0o755);
        }
        atomic_symlink(&layout.current_link(), &layout.releases_dir().join(REL_A)).expect("link");
        let entry = |name| home.join("bin").join(name).display().to_string();
        let (node, web, dir) = (
            entry("node_entry.py"),
            entry("web_entry.py"),
            home.display().to_string(),
        );
        write_plist(&agents, HOST, &["python", &node, "--home", &dir]);
        write_plist(
            &agents,
            WEB,
            &["python", &web, "--home", &dir, "--port", "8290"],
        );
        write_plist(
            &agents,
            SIDECAR,
            &["python", &node, "--home", &dir, "--module", "helper"],
        );
        write_plist(&agents, BRIDGE, &["/old/python", "--unit", "1"]);
        Self::write_config(&home, "demo", 128);

        let config = load_root_config(&home, &user, Some(agents)).expect("config");
        let fake = FakeSupervisor::new(home.clone());
        let _ = fake.seed_running(HOST, Some(REL_A), vec![18281]);
        let _ = fake.seed_running(WEB, Some(REL_A), vec![8290]);
        let _ = fake.seed_running(SIDECAR, Some(REL_A), Vec::new());
        let _ = fake.seed_running(BRIDGE, None, Vec::new());
        let supervisor = Arc::new(Supervisor {
            fake,
            dead: Mutex::default(),
            unknown: Mutex::default(),
        });
        let clock = Arc::new(ManualClock::default());
        let prober = Arc::new(ScriptedProber {
            host: FakeHostProber::new(home),
            clock: Arc::clone(&clock),
            answer: Mutex::new(Box::new(|health, _| Some(health))),
        });
        let rt = Arc::new(RootRuntime {
            config,
            supervisor: supervisor.clone(),
            prober: prober.clone(),
            clock: clock.clone(),
            stage_builder: Arc::new(FakeStageBuilder),
            unit_renderer: Arc::new(FakeUnitRenderer),
            helper_converger: Arc::new(NoopPermissionsHelperConverger),
            uid: 501,
            root_pid: std::process::id(),
            root_sha: Some(SHA_A.to_owned()),
            op_delay: Duration::ZERO,
        });
        Self {
            rt,
            clock,
            prober,
            supervisor,
            layout,
            tmp,
        }
    }

    fn write_config(home: &Path, node: &str, min_free_mb: u64) {
        let config = json!({
            "node": node, "cluster": "test", "port": 18281,
            "deploy": {
                "python_bin": "/opt/toolchain/bin/python3.12", "uv_bin": "/opt/toolchain/bin/uv",
                "host_label": HOST, "web_label": WEB, "browser_port": 8280, "web_port": 8290,
                "root_port": 18283, "min_free_mb": min_free_mb,
                "host": {"browser_session_db": home.join("state/sessions.sqlite3")}
            }
        });
        write(&home.join("host.json"), config.to_string(), 0o600);
    }

    fn answer(
        &self,
        script: impl Fn(HostHealth, f64) -> Option<HostHealth> + Send + Sync + 'static,
    ) {
        *self.prober.answer.lock().expect("answer") = Box::new(script);
    }

    fn kill(&self, label: &'static str) {
        let _ = self.supervisor.dead.lock().expect("dead").insert(label);
    }

    fn start(&self) -> meiva_host_root::wire::RootLifecycleReply {
        start_services(&self.rt, &RootLifecycleRequest::default())
    }

    fn activate(&self, include_bridges: bool) -> meiva_host_root::wire::RootActivateReply {
        let req = json!({"release_id": REL_B, "include_bridges": include_bridges});
        let req: RootActivateRequest = serde_json::from_value(req).expect("request");
        activate_release(&self.rt, &req)
    }

    fn stop(&self) -> meiva_host_root::wire::RootLifecycleReply {
        stop_services(&self.rt, &RootLifecycleRequest::default())
    }

    /// Have `host.json` name a Meiva Harness, of which only the releases `installed` are there.
    fn configure_harness(&self, installed: &[&str]) -> PathBuf {
        let harness = self.tmp.0.join("user/.meiva/harness");
        for sha in installed {
            fs::create_dir_all(harness.join("releases").join(sha)).expect("harness release");
        }
        let path = self.layout.config_path();
        let mut config: Value =
            serde_json::from_slice(&fs::read(&path).expect("host.json")).expect("json");
        config["meiva_harness_executable"] = json!(harness.join("current/bin/meiva-harness"));
        write(&path, config.to_string(), 0o600);
        harness.join("current")
    }

    fn deploy_status(&self) -> Value {
        let path = self.layout.deploy_runs_dir().join(format!("{REL_B}.json"));
        serde_json::from_slice(&fs::read(path).expect("status file")).expect("status json")
    }

    fn stage(&self, committed_at: &str) -> Result<(), StageError> {
        let archive = self.layout.deploy_staging_dir().join("upload-1.tar.gz");
        write(&archive, release_archive(SHA_B, committed_at), 0o600);
        stage_release(&self.rt, &archive, "rel-new", SHA_B, false).map(|_| ())
    }
}

fn release_archive(sha: &str, committed_at: &str) -> Vec<u8> {
    let data = record(sha, committed_at);
    let mut header = tar::Header::new_gnu();
    header.set_mode(0o644);
    header.set_size(data.len() as u64);
    let mut tar = tar::Builder::new(GzEncoder::new(Vec::new(), Compression::fast()));
    tar.append_data(&mut header, RELEASE_RECORD, data.as_bytes())
        .expect("append");
    tar.into_inner().expect("tar").finish().expect("gzip")
}

/// One request; `None` when nobody answers it.
fn http(port: u16, method: &str, path: &str, headers: &[(&str, &str)], body: &[u8]) -> Option<u16> {
    let mut stream = TcpStream::connect(("127.0.0.1", port)).expect("connect");
    stream
        .set_read_timeout(Some(Duration::from_secs(5)))
        .expect("read timeout");
    let mut request = format!(
        "{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\
         Authorization: Bearer {TOKEN}\r\nContent-Length: {}\r\n",
        body.len()
    );
    for (name, value) in headers {
        request.push_str(&format!("{name}: {value}\r\n"));
    }
    request.push_str("\r\n");
    stream.write_all(request.as_bytes()).expect("send head");
    stream.write_all(body).expect("send body");
    let mut status = [0u8; 12];
    stream.read_exact(&mut status).ok()?;
    std::str::from_utf8(&status[9..]).ok()?.parse().ok()
}

// --- the Host and the services beside it ---------------------------------------------------------

#[test]
fn a_healthy_start_and_activation_report_nothing() {
    let rig = Rig::new();
    let start = rig.start();
    assert!(start.ok && start.degraded.is_empty(), "{start:?}");
    let activation = rig.activate(true);
    assert!(
        activation.ok && activation.degraded.is_empty(),
        "{activation:?}"
    );
    assert_eq!(rig.clock.monotonic_s(), 0.0);
}

#[test]
fn a_bridge_that_does_not_run_is_reported() {
    let line = [format!("{BRIDGE}: it is not running")];
    let rig = Rig::new();
    rig.kill(BRIDGE);
    let start = rig.start();
    assert!(start.ok, "{start:?}");
    assert_eq!(start.degraded, line);
    let activation = rig.activate(true);
    assert!(activation.ok, "{activation:?}");
    assert_eq!(activation.degraded, line);
}

#[test]
fn a_service_that_cannot_be_started_is_reported_once_and_not_waited_for() {
    let rig = Rig::new();
    rig.supervisor.fake.set_fail_on(Some(SIDECAR));
    rig.kill(SIDECAR);
    let line = [format!("helper: injected reload failure for {SIDECAR}")];
    let start = rig.start();
    assert!(start.ok, "{start:?}");
    assert_eq!(start.degraded, line);
    let activation = rig.activate(true);
    assert!(activation.ok, "{activation:?}");
    assert_eq!(activation.degraded, line);
    assert_eq!(rig.clock.monotonic_s(), 0.0);
}

#[test]
fn a_host_that_ends_while_the_others_start_fails_the_operation() {
    // The Host is gone one second in, while the sidecar that never comes up is waited for.
    let until_1s = |health, now| (now < 1.0).then_some(health);
    let rig = Rig::new();
    rig.kill(SIDECAR);
    rig.answer(until_1s);
    let start = rig.start();
    assert!(!start.ok, "{start:?}");
    let error = start.error.expect("error");
    assert!(error.contains("the Host stopped serving"), "{error}");

    let rig = Rig::new();
    rig.kill(SIDECAR);
    rig.answer(until_1s);
    let activation = rig.activate(false);
    assert!(!activation.ok, "{activation:?}");
    assert_eq!(rig.deploy_status()["failed_service"], "host");
}

#[test]
fn side_services_of_the_host_get_time_to_come_up() {
    let up_after = |seconds: f64| {
        move |mut health: HostHealth, now: f64| {
            health.side_services = vec![SideServiceHealth {
                name: "search".to_owned(),
                state: if now < seconds { "starting" } else { "up" }.to_owned(),
                reason: None,
            }];
            Some(health)
        }
    };
    let rig = Rig::new();
    rig.answer(up_after(5.0));
    let start = rig.start();
    assert!(start.ok && start.degraded.is_empty(), "{start:?}");
    rig.answer(up_after(10.0));
    let activation = rig.activate(false);
    assert!(
        activation.ok && activation.degraded.is_empty(),
        "{activation:?}"
    );
    rig.answer(up_after(f64::INFINITY));
    assert_eq!(rig.start().degraded, ["search: still starting"]);
}

#[test]
fn only_an_activation_requires_that_an_agent_database_opens() {
    let rig = Rig::new();
    rig.answer(|mut health, _| {
        health.no_agent_database_opens = true;
        Some(health)
    });
    let start = rig.start();
    assert!(start.ok, "{start:?}");
    let activation = rig.activate(false);
    assert!(!activation.ok, "{activation:?}");
}

#[test]
fn a_failed_activation_says_where_it_stopped() {
    let rig = Rig::new();
    rig.answer(|_, _| None);
    let error = rig.activate(false).error.expect("error");
    assert!(
        error.ends_with(&format!(
            "{REL_A} is active and its Host was asked to stop; run `meiva stop`, then `meiva start`"
        )),
        "{error}"
    );

    let rig = Rig::new();
    rig.supervisor.fake.set_fail_on(Some(HOST));
    let error = rig.activate(false).error.expect("error");
    assert!(
        error.ends_with(&format!(
            "{REL_B} is active and the Host is stopped; `meiva start` starts it"
        )),
        "{error}"
    );
    assert_eq!(rig.deploy_status()["failed_service"], Value::Null);
}

// --- staging -------------------------------------------------------------------------------------

#[test]
fn a_host_whose_state_is_unknown_is_stopped_only_by_force_or_by_name() {
    let rig = Rig::new();
    let _ = rig.supervisor.unknown.lock().expect("unknown").insert(HOST);
    let reply = rig.activate(false);
    assert!(!reply.ok);
    let error = reply.error.expect("error");
    assert!(
        error.starts_with(&format!("whether {HOST} runs is unknown")),
        "{error}"
    );
    assert_eq!(rig.supervisor.fake.calls(), Vec::<String>::new());
    assert_eq!(reply.current_release.as_deref(), Some(REL_A));

    let reply = rig.stop();
    assert!(reply.ok, "{:?}", reply.error);
    assert_eq!(
        reply.degraded,
        ["host: it was stopped without waiting for its turns, because its state is unknown"]
    );
    assert!(rig
        .supervisor
        .fake
        .calls()
        .contains(&format!("stop:{HOST}")));

    let rig = Rig::new();
    let _ = rig.supervisor.unknown.lock().expect("unknown").insert(HOST);
    let forced = json!({"release_id": REL_B, "force": true, "health_timeout_s": 1.0});
    let _ = activate_release(
        &rig.rt,
        &serde_json::from_value(forced).expect("forced request"),
    );
    assert!(rig
        .supervisor
        .fake
        .calls()
        .contains(&format!("stop:{HOST}")));
}

#[test]
fn a_stop_names_a_bridge_that_it_cannot_stop() {
    let rig = Rig::new();
    let plist = rig.rt.config.agents_dir.join(format!("{BRIDGE}.plist"));
    let xml = format!("<plist><dict><key>Label</key><string>{BRIDGE}</string></dict></plist>");
    write(&plist, xml, 0o600);
    let reply = rig.stop();
    assert!(reply.ok, "{:?}", reply.error);
    assert_eq!(reply.degraded.len(), 1, "{:?}", reply.degraded);
    assert!(reply.degraded[0].starts_with(&format!("{BRIDGE}: Bridge plist ProgramArguments")));
}

#[test]
fn bridges_that_cannot_be_listed_are_not_taken_for_none() {
    let rig = Rig::new();
    let agents = rig.rt.config.agents_dir.clone();
    if unsafe { libc::geteuid() } != 0 {
        fs::set_permissions(&agents, fs::Permissions::from_mode(0o000)).expect("chmod");
        let reply = rig.stop();
        fs::set_permissions(&agents, fs::Permissions::from_mode(0o700)).expect("chmod");
        assert_eq!(reply.degraded.len(), 1, "{:?}", reply.degraded);
        assert!(reply.degraded[0].starts_with("bridges: "));
    }
    fs::remove_dir_all(&agents).expect("remove");
    assert_eq!(rig.stop().degraded, Vec::<String>::new());
    write(&agents, "a file", 0o600);
    let reply = rig.stop();
    assert_eq!(reply.degraded.len(), 1, "{:?}", reply.degraded);
    assert!(reply.degraded[0].starts_with("bridges: "));
}

#[test]
fn an_update_that_gives_the_turns_no_time_still_asks_the_host() {
    let request = json!({"release_id": REL_B, "drain_timeout_s": 0.0});
    let request: RootActivateRequest = serde_json::from_value(request).expect("request");
    let rig = Rig::new();
    rig.answer(|_, _| None);
    let reply = activate_release(&rig.rt, &request);
    assert!(!reply.ok);
    let error = reply.error.expect("error");
    assert!(error.contains("runs but does not answer"), "{error}");
    assert_eq!(rig.supervisor.fake.calls(), Vec::<String>::new());
    assert_eq!(reply.current_release.as_deref(), Some(REL_A));

    let rig = Rig::new();
    let reply = activate_release(&rig.rt, &request);
    assert!(reply.ok, "{:?}", reply.error);
    assert_eq!(rig.deploy_status()["quiesce"]["drained"], json!(true));

    // An explicit stop without time is the forced one: it asks nobody, and has nothing to say.
    let rig = Rig::new();
    rig.answer(|_, _| None);
    let request = json!({"drain_timeout_s": 0.0});
    let reply = stop_services(&rig.rt, &serde_json::from_value(request).expect("request"));
    assert!(reply.ok && reply.degraded.is_empty(), "{reply:?}");
}

#[test]
fn an_activation_without_the_harness_of_its_release_changes_nothing() {
    let rig = Rig::new();
    let _ = rig.configure_harness(&[SHA_A]);
    let reply = rig.activate(false);
    assert!(!reply.ok);
    let error = reply.error.expect("error");
    assert!(
        error.contains(&format!("Meiva Harness of commit {SHA_B} is not installed")),
        "{error}"
    );
    assert_eq!(rig.supervisor.fake.calls(), Vec::<String>::new());
    assert_eq!(reply.current_release.as_deref(), Some(REL_A));

    let current = rig.configure_harness(&[SHA_B]);
    let reply = rig.activate(false);
    assert!(reply.ok, "{:?}", reply.error);
    let target = fs::read_link(current).expect("harness link");
    assert!(target.ends_with(SHA_B), "{}", target.display());
}

#[test]
fn a_start_without_the_harness_of_its_release_says_so() {
    let rig = Rig::new();
    let _ = rig.configure_harness(&[SHA_B]);
    let reply = rig.start();
    assert!(reply.ok, "{:?}", reply.error);
    assert_eq!(reply.degraded.len(), 1, "{:?}", reply.degraded);
    let line = format!("harness: the Meiva Harness of commit {SHA_A} is not installed");
    assert!(reply.degraded[0].starts_with(&line));
}

#[test]
fn a_harness_link_that_cannot_be_replaced_keeps_the_release_to_go_back_to() {
    let rig = Rig::new();
    let before = rig.layout.releases_dir().join("rel-before");
    fs::create_dir_all(&before).expect("mkdir");
    atomic_symlink(&rig.layout.previous_link(), &before).expect("previous");
    let current = rig.configure_harness(&[SHA_B]);
    fs::create_dir_all(current.join("in-the-way")).expect("mkdir");
    let reply = rig.activate(false);
    assert!(!reply.ok);
    assert!(reply.error.expect("error").contains("harness current"));
    assert_eq!(reply.current_release.as_deref(), Some(REL_A));
    assert_eq!(reply.previous_release.as_deref(), Some("rel-before"));
}

#[test]
fn a_stage_reads_the_host_json_of_that_moment() {
    let rig = Rig::new();
    let home = rig.tmp.0.join("host");
    rig.stage("2026-12-25T08:00:00Z").expect("stages");
    Rig::write_config(&home, "demo", u64::from(u32::MAX));
    let err = rig.stage("2026-12-25T08:00:00Z").expect_err("disk");
    assert!(matches!(&err, StageError::Internal(e) if e.contains("Insufficient disk space")));
    Rig::write_config(&home, "renamed", 128);
    let err = rig.stage("2026-12-25T08:00:00Z").expect_err("renamed");
    assert!(matches!(&err, StageError::Internal(e) if e.contains("names this host renamed")));
}

#[test]
fn a_full_disk_is_cleared_of_what_earlier_stages_left() {
    let mut rig = Rig::new();
    let staging = rig.layout.deploy_staging_dir();
    write(&staging.join("root-stage-rel-old/big.bin"), "x", 0o600);
    write(&staging.join("upload-old.tar.gz"), "x", 0o600);
    Rig::write_config(&rig.tmp.0.join("host"), "demo", u64::from(u32::MAX));
    Arc::get_mut(&mut rig.rt)
        .expect("only owner")
        .config
        .min_free_mb = u64::from(u32::MAX);
    let _ = rig.stage("2026-12-25T08:00:00Z").expect_err("still full");
    let left: Vec<_> = fs::read_dir(&staging)
        .expect("staging")
        .map(|entry| entry.expect("entry").file_name())
        .collect();
    assert_eq!(left, ["upload-1.tar.gz"]);
}

fn stage_with(script: &str, timeout: Duration) -> Result<Vec<String>, String> {
    let rig = Rig::new();
    let program = rig.tmp.0.join("stage.sh");
    write(&program, format!("#!/bin/sh\n{script}\n"), 0o755);
    SubprocessStageBuilder::new(Some(program), timeout)
        .build(&rig.tmp.0, REL_B, SHA_B, false, &[], &rig.rt.config)
        .map(|built| built.staged_bridges)
}

const STAGED: &str =
    r#"echo '{"staged_bridges":[],"prune":{"status":"ok","removed":{}},"prune_s":0}'"#;

#[test]
fn a_killed_stage_is_not_called_a_timeout() {
    let err = stage_with("echo building >&2; kill -9 $$", Duration::from_secs(60))
        .expect_err("killed by a signal");
    assert!(
        err.contains("killed by signal 9") && err.contains("building"),
        "{err}"
    );
}

#[test]
fn a_stage_that_leaves_a_process_behind_does_not_hang() {
    let started = Instant::now();
    let staged = stage_with(&format!("sleep 20 &\n{STAGED}"), Duration::from_secs(60));
    assert_eq!(staged, Ok(Vec::new()));
    assert!(started.elapsed() < Duration::from_secs(10));
}

#[test]
fn a_stage_timeout_past_the_end_of_the_clock_is_no_timeout() {
    assert_eq!(
        stage_with(STAGED, Duration::from_secs(u64::MAX)),
        Ok(Vec::new())
    );
}

// --- requests ------------------------------------------------------------------------------------

#[test]
fn a_release_record_whose_time_is_not_ascii_is_refused() {
    let rig = Rig::new();
    let server = RootServer::bind("127.0.0.1:0", Arc::clone(&rig.rt), 1024 * 1024).expect("bind");
    let port = server.port();
    let archive = release_archive(SHA_B, "2026-12-25T08:00:0\u{e9}Z");
    let headers = [
        (ROOT_RELEASE_ID_HEADER, "rel-new"),
        (ROOT_RELEASE_SHA_HEADER, SHA_B),
    ];
    // More often than there are workers.
    for _ in 0..10 {
        let code = http(port, "POST", ROOT_STAGE_PATH, &headers, &archive);
        assert_eq!(code, Some(400));
    }
    server.shutdown();
}

#[test]
fn a_timeout_that_no_timer_can_hold_is_refused() {
    let rig = Rig::new();
    let server = RootServer::bind("127.0.0.1:0", Arc::clone(&rig.rt), 1024 * 1024).expect("bind");
    let port = server.port();
    let activate = format!(r#"{{"release_id":"{REL_B}","drain_timeout_s":1e300}}"#);
    for (path, body) in [
        (ROOT_STOP_PATH, r#"{"drain_timeout_s":1e300}"#),
        (ROOT_START_PATH, r#"{"web_health_timeout_s":1e300}"#),
        (ROOT_ACTIVATE_PATH, activate.as_str()),
    ] {
        let code = http(port, "POST", path, &[], body.as_bytes());
        assert_eq!(code, Some(400), "{path}");
    }
    server.shutdown();
}

#[test]
fn a_panic_costs_one_request_and_no_worker() {
    let rig = Rig::new();
    let server = RootServer::bind("127.0.0.1:0", Arc::clone(&rig.rt), 1024 * 1024).expect("bind");
    let port = server.port();
    rig.answer(|_, _| panic!("injected"));
    for _ in 0..10 {
        let code = http(port, "POST", ROOT_START_PATH, &[], b"{}");
        assert_eq!(code, Some(500));
    }
    *rig.prober
        .answer
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = Box::new(|health, _| Some(health));
    assert_eq!(http(port, "GET", ROOT_STATUS_PATH, &[], b""), Some(200));
    assert_eq!(http(port, "POST", ROOT_START_PATH, &[], b"{}"), Some(200));
    server.shutdown();
}

#[test]
fn an_argument_that_is_not_utf8_is_an_error_and_no_panic() {
    let output = Command::new(env!("CARGO_BIN_EXE_meiva-host-root"))
        .arg("--host-home")
        .arg(OsString::from_vec(vec![b'/', 0xff]))
        .output()
        .expect("run");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    assert!(stderr.contains("not valid UTF-8"), "{stderr}");
}
