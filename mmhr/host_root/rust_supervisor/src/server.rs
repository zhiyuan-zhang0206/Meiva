//! Synchronous multi-worker HTTP/1.1 server implementing `/root/v1/*`.

use std::fs;
use std::io::{self, Read, Write};
use std::panic::{self, AssertUnwindSafe};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;

use serde::de::DeserializeOwned;
use serde::Serialize;
use tiny_http::{Header, Method, Request, Response, Server};

use crate::activate::activate_release;
use crate::auth::verify_bearer;
use crate::config::{read_bearer_token, read_release_record};
use crate::fs_ops::{create_unique_temp_file, HostLayout};
use crate::lifecycle::{
    get_status, stage_release, start_services, stop_services, RootRuntime, StageError,
};
use crate::wire::{
    validate_git_sha, validate_release_id, RootActivateRequest, RootErrorReply,
    RootLifecycleRequest, RootStageReply, ROOT_ACTIVATE_PATH, ROOT_RELEASE_ID_HEADER,
    ROOT_RELEASE_SHA_HEADER, ROOT_STAGE_PATH, ROOT_START_PATH, ROOT_STATUS_PATH, ROOT_STOP_PATH,
};

const WORKER_COUNT: usize = 8;
const STREAM_CHUNK_BYTES: usize = 64 * 1024;

struct OperationGuard {
    flag: Arc<AtomicBool>,
}

impl OperationGuard {
    fn try_acquire(flag: &Arc<AtomicBool>) -> Option<Self> {
        flag.compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .ok()
            .map(|_| Self {
                flag: Arc::clone(flag),
            })
    }
}

impl Drop for OperationGuard {
    fn drop(&mut self) {
        self.flag.store(false, Ordering::Release);
    }
}

/// Runs a mutating operation under the single-flight guard and releases the lock
/// before the caller writes the HTTP response, preventing back-to-back 409 races.
fn run_exclusive<T>(busy: &Arc<AtomicBool>, op: impl FnOnce() -> T) -> Option<T> {
    let guard = OperationGuard::try_acquire(busy)?;
    let out = op();
    drop(guard);
    Some(out)
}

pub struct RootServer {
    server: Arc<Server>,
    workers: Vec<thread::JoinHandle<()>>,
    listen_port: u16,
    shutdown: Arc<AtomicBool>,
}

impl RootServer {
    pub fn bind(
        bind_addr: &str,
        runtime: Arc<RootRuntime>,
        max_archive_bytes: u64,
    ) -> Result<Self, String> {
        let server = Arc::new(
            Server::http(bind_addr).map_err(|err| format!("failed binding {bind_addr}: {err}"))?,
        );
        let listen_port = server
            .server_addr()
            .to_ip()
            .map_or(runtime.config.root_port, |addr| addr.port());
        let busy = Arc::new(AtomicBool::new(false));
        let shutdown = Arc::new(AtomicBool::new(false));
        let mut workers = Vec::with_capacity(WORKER_COUNT);
        for idx in 0..WORKER_COUNT {
            let srv = Arc::clone(&server);
            let rt = Arc::clone(&runtime);
            let op_busy = Arc::clone(&busy);
            let exit_flag = Arc::clone(&shutdown);
            let handle = thread::Builder::new()
                .name(format!("root-http-{idx}"))
                .spawn(move || {
                    for request in srv.incoming_requests() {
                        // A worker that unwinds is gone for good, and without workers this
                        // process lives on but serves nobody. The dropped request answers 500.
                        let handled = panic::catch_unwind(AssertUnwindSafe(|| {
                            handle_request(request, &rt, &op_busy, &exit_flag, max_archive_bytes);
                        }));
                        if handled.is_err() {
                            eprintln!("meiva-host-root: a request handler panicked");
                        }
                    }
                })
                .map_err(|err| format!("failed spawning worker thread: {err}"))?;
            workers.push(handle);
        }
        Ok(Self {
            server,
            workers,
            listen_port,
            shutdown,
        })
    }

    pub fn port(&self) -> u16 {
        self.listen_port
    }

    pub fn should_exit(&self) -> bool {
        self.shutdown.load(Ordering::SeqCst)
    }

    pub fn shutdown(self) {
        for _ in 0..WORKER_COUNT {
            self.server.unblock();
        }
        for handle in self.workers {
            let _ = handle.join();
        }
    }
}

fn json_response<T: Serialize>(status: u16, payload: &T) -> Response<io::Cursor<Vec<u8>>> {
    let body = serde_json::to_vec(payload)
        .unwrap_or_else(|_| b"{\"error\":\"serialization failed\"}".to_vec());
    let header =
        Header::from_bytes(&b"Content-Type"[..], &b"application/json"[..]).expect("static header");
    Response::from_data(body)
        .with_status_code(status)
        .with_header(header)
}

fn respond_error(request: Request, status: u16, message: impl Into<String>) {
    let _ = request.respond(json_response(
        status,
        &RootErrorReply {
            error: message.into(),
        },
    ));
}

fn header_value<'a>(request: &'a Request, name: &str) -> Option<&'a str> {
    request
        .headers()
        .iter()
        .find(|h| h.field.as_str().as_str().eq_ignore_ascii_case(name))
        .map(|h| h.value.as_str())
}

fn header_count(request: &Request, name: &str) -> usize {
    request
        .headers()
        .iter()
        .filter(|h| h.field.as_str().as_str().eq_ignore_ascii_case(name))
        .count()
}

fn validate_framing_headers(request: &Request) -> Result<Option<u64>, (u16, String)> {
    let mut content_length: Option<u64> = None;
    let mut has_transfer_encoding = false;
    for h in request.headers() {
        let name = h.field.as_str().as_str();
        if name.eq_ignore_ascii_case("content-length") {
            if content_length.is_some() {
                return Err((400, "duplicate Content-Length header".to_owned()));
            }
            let val = h.value.as_str().trim_matches(|c| c == ' ' || c == '\t');
            if val.is_empty() || !val.bytes().all(|b| b.is_ascii_digit()) {
                return Err((400, "invalid Content-Length header".to_owned()));
            }
            let parsed = val
                .parse::<u64>()
                .map_err(|_| (400, "Content-Length header overflow".to_owned()))?;
            content_length = Some(parsed);
        } else if name.eq_ignore_ascii_case("transfer-encoding") {
            let val = h.value.as_str().trim_matches(|c| c == ' ' || c == '\t');
            if has_transfer_encoding || !val.eq_ignore_ascii_case("chunked") {
                return Err((400, "unsupported Transfer-Encoding header".to_owned()));
            }
            has_transfer_encoding = true;
        }
    }
    if has_transfer_encoding && content_length.is_some() {
        return Err((
            400,
            "conflicting Content-Length and Transfer-Encoding headers".to_owned(),
        ));
    }
    Ok(content_length)
}

fn split_path_and_query(url: &str) -> (&str, Option<&str>) {
    match url.split_once('?') {
        Some((p, q)) => (p, Some(q)),
        None => (url, None),
    }
}

fn parse_include_bridges(query: Option<&str>) -> Result<bool, String> {
    let Some(q) = query else {
        return Ok(true);
    };
    let mut found: Option<bool> = None;
    for pair in q.split('&') {
        if pair.is_empty() {
            continue;
        }
        if let Some((k, v)) = pair.split_once('=') {
            if k == "include_bridges" {
                if found.is_some() {
                    return Err("duplicate include_bridges query parameter".to_owned());
                }
                let parsed = match v.to_ascii_lowercase().as_str() {
                    "true" | "1" | "yes" | "on" => true,
                    "false" | "0" | "no" | "off" => false,
                    _ => return Err(format!("invalid include_bridges query value: {v:?}")),
                };
                found = Some(parsed);
            }
        }
    }
    Ok(found.unwrap_or(true))
}

fn parse_json_body<T: DeserializeOwned + Default>(
    request: &mut Request,
    allow_empty: bool,
) -> Result<T, String> {
    let mut raw = Vec::new();
    let mut limited = request.as_reader().take(1024 * 1024 + 1);
    limited
        .read_to_end(&mut raw)
        .map_err(|err| format!("failed reading request body: {err}"))?;
    if raw.len() > 1024 * 1024 {
        return Err("request body exceeds 1 MiB".to_owned());
    }
    if raw.iter().all(|b| b.is_ascii_whitespace()) {
        if allow_empty {
            return Ok(T::default());
        }
        return Err("request body is required".to_owned());
    }
    serde_json::from_slice(&raw).map_err(|err| format!("invalid request body: {err}"))
}

fn parse_json_body_required<T: DeserializeOwned>(request: &mut Request) -> Result<T, String> {
    let mut raw = Vec::new();
    let mut limited = request.as_reader().take(1024 * 1024 + 1);
    limited
        .read_to_end(&mut raw)
        .map_err(|err| format!("failed reading request body: {err}"))?;
    if raw.len() > 1024 * 1024 {
        return Err("request body exceeds 1 MiB".to_owned());
    }
    if raw.iter().all(|b| b.is_ascii_whitespace()) {
        return Err("request body is required".to_owned());
    }
    serde_json::from_slice(&raw).map_err(|err| format!("invalid request body: {err}"))
}

fn stream_archive_to_temp(
    request: &mut Request,
    staging_dir: &std::path::Path,
    max_archive_bytes: u64,
) -> Result<PathBuf, (u16, String)> {
    let (archive_path, mut file) = create_unique_temp_file(staging_dir, "upload-", ".tar.gz")
        .map_err(|err| (500, format!("failed creating temp archive: {err}")))?;
    let mut buf = vec![0u8; STREAM_CHUNK_BYTES];
    let mut total: u64 = 0;
    let reader = request.as_reader();
    let res = (|| -> Result<(), (u16, String)> {
        loop {
            let n = reader
                .read(&mut buf)
                .map_err(|err| (400, format!("failed reading archive stream: {err}")))?;
            if n == 0 {
                break;
            }
            total = total.saturating_add(n as u64);
            if total > max_archive_bytes {
                return Err((
                    413,
                    format!("release archive exceeds {max_archive_bytes} bytes"),
                ));
            }
            file.write_all(&buf[..n])
                .map_err(|err| (500, format!("failed writing temp archive: {err}")))?;
        }
        file.flush()
            .map_err(|err| (500, format!("failed flushing temp archive: {err}")))?;
        Ok(())
    })();
    drop(file);
    if let Err(err) = res {
        let _ = fs::remove_file(&archive_path);
        return Err(err);
    }
    if total == 0 {
        let _ = fs::remove_file(&archive_path);
        return Err((400, "release archive body is empty".to_owned()));
    }
    Ok(archive_path)
}

fn runs_another_commit(host_home: &Path, release_id: &str, root_sha: Option<&str>) -> bool {
    let Some(expected) = root_sha else {
        return false;
    };
    let release_dir = HostLayout::new(host_home.to_path_buf())
        .releases_dir()
        .join(release_id);
    read_release_record(&release_dir)
        .ok()
        .flatten()
        .is_some_and(|record| record.commit != expected)
}

fn handle_request(
    mut request: Request,
    rt: &Arc<RootRuntime>,
    busy: &Arc<AtomicBool>,
    exit_flag: &Arc<AtomicBool>,
    max_archive_bytes: u64,
) {
    let content_length = match validate_framing_headers(&request) {
        Ok(cl) => cl,
        Err((status, msg)) => return respond_error(request, status, msg),
    };
    let Some(expected) = read_bearer_token(&rt.config.host_home) else {
        respond_error(request, 503, "meiva.token unavailable");
        return;
    };
    if header_count(&request, "Authorization") != 1
        || !verify_bearer(header_value(&request, "Authorization"), &expected)
    {
        respond_error(request, 401, "unauthorized");
        return;
    }

    let method = request.method().clone();
    let url = request.url().to_owned();
    let (path, query) = split_path_and_query(&url);

    match (method, path) {
        (Method::Get, ROOT_STATUS_PATH) => {
            let _ = request.respond(json_response(200, &get_status(rt)));
        }
        (Method::Post, ROOT_STOP_PATH) => {
            let req: RootLifecycleRequest = match parse_json_body(&mut request, true) {
                Ok(parsed) => parsed,
                Err(err) => return respond_error(request, 400, err),
            };
            if let Err(err) = req.validate() {
                return respond_error(request, 400, err);
            }
            let Some(reply) = run_exclusive(busy, || stop_services(rt, &req)) else {
                return respond_error(request, 409, "another root operation is already in flight");
            };
            let status = if reply.ok { 200 } else { 500 };
            let _ = request.respond(json_response(status, &reply));
        }
        (Method::Post, ROOT_START_PATH) => {
            let req: RootLifecycleRequest = match parse_json_body(&mut request, true) {
                Ok(parsed) => parsed,
                Err(err) => return respond_error(request, 400, err),
            };
            if let Err(err) = req.validate() {
                return respond_error(request, 400, err);
            }
            let Some(reply) = run_exclusive(busy, || start_services(rt, &req)) else {
                return respond_error(request, 409, "another root operation is already in flight");
            };
            let status = if reply.ok { 200 } else { 500 };
            let _ = request.respond(json_response(status, &reply));
        }
        (Method::Post, ROOT_STAGE_PATH) => {
            if header_count(&request, ROOT_RELEASE_ID_HEADER) > 1
                || header_count(&request, ROOT_RELEASE_SHA_HEADER) > 1
            {
                return respond_error(request, 400, "duplicate release metadata header");
            }
            if content_length.is_some_and(|len| len > max_archive_bytes) {
                return respond_error(
                    request,
                    413,
                    format!("release archive exceeds {max_archive_bytes} bytes"),
                );
            }
            let raw_id = header_value(&request, ROOT_RELEASE_ID_HEADER)
                .unwrap_or("")
                .trim()
                .to_owned();
            let raw_sha = header_value(&request, ROOT_RELEASE_SHA_HEADER)
                .unwrap_or("")
                .trim()
                .to_owned();
            if raw_id.is_empty() {
                return respond_error(
                    request,
                    400,
                    format!("missing {ROOT_RELEASE_ID_HEADER} header"),
                );
            }
            if raw_sha.is_empty() {
                return respond_error(
                    request,
                    400,
                    format!("missing {ROOT_RELEASE_SHA_HEADER} header"),
                );
            }
            let release_id = match validate_release_id(&raw_id) {
                Ok(v) => v,
                Err(err) => return respond_error(request, 400, err),
            };
            let sha = match validate_git_sha(&raw_sha) {
                Ok(v) => v,
                Err(err) => return respond_error(request, 400, err),
            };
            let include_bridges = match parse_include_bridges(query) {
                Ok(v) => v,
                Err(err) => return respond_error(request, 400, err),
            };
            let staging_dir = HostLayout::new(rt.config.host_home.clone()).deploy_staging_dir();
            let Some(stream_or_stage) = run_exclusive(busy, || {
                let archive_path =
                    stream_archive_to_temp(&mut request, &staging_dir, max_archive_bytes)?;
                let stage_res =
                    stage_release(rt, &archive_path, &release_id, &sha, include_bridges);
                let _ = fs::remove_file(&archive_path);
                Ok(stage_res)
            }) else {
                return respond_error(request, 409, "another root operation is already in flight");
            };
            let stage_res = match stream_or_stage {
                Ok(res) => res,
                Err((status, msg)) => return respond_error(request, status, msg),
            };
            match stage_res {
                Ok(reply) => {
                    let _ = request.respond(json_response(200, &reply));
                }
                Err(StageError::BadRequest(msg)) => {
                    let reply = RootStageReply {
                        node: rt.config.node.clone(),
                        ok: false,
                        release_id,
                        sha,
                        staged_bridges: Vec::new(),
                        error: Some(msg),
                    };
                    let _ = request.respond(json_response(400, &reply));
                }
                Err(StageError::Internal(msg)) => {
                    let reply = RootStageReply {
                        node: rt.config.node.clone(),
                        ok: false,
                        release_id,
                        sha,
                        staged_bridges: Vec::new(),
                        error: Some(msg),
                    };
                    let _ = request.respond(json_response(500, &reply));
                }
            }
        }
        (Method::Post, ROOT_ACTIVATE_PATH) => {
            let req: RootActivateRequest = match parse_json_body_required(&mut request) {
                Ok(parsed) => parsed,
                Err(err) => return respond_error(request, 400, err),
            };
            if let Err(err) = req.validate() {
                return respond_error(request, 400, err);
            }
            let Some(reply) = run_exclusive(busy, || activate_release(rt, &req)) else {
                return respond_error(request, 409, "another root operation is already in flight");
            };
            let status = if reply.ok { 200 } else { 500 };
            let should_exit = reply.ok
                && runs_another_commit(
                    &rt.config.host_home,
                    &reply.release_id,
                    rt.root_sha.as_deref(),
                );
            let _ = request.respond(json_response(status, &reply));
            if should_exit {
                // Triggered only after the HTTP reply is sent so launchd/systemd restarts
                // the supervisor from the newly activated `current` release.
                exit_flag.store(true, Ordering::SeqCst);
            }
        }
        (
            _,
            ROOT_STATUS_PATH | ROOT_STOP_PATH | ROOT_START_PATH | ROOT_STAGE_PATH
            | ROOT_ACTIVATE_PATH,
        ) => respond_error(request, 405, "method not allowed"),
        _ => respond_error(request, 404, "not found"),
    }
}
