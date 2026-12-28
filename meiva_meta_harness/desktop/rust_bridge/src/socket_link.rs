//! Unix domain socket transport with bounded dial retries, monotonic deadlines,
//! and strict no-retry-after-write semantics.
//! Mirrors `SocketLink`, `ReconnectingLink`, and `dial_unix_socket` in
//! `meiva_meta_harness/desktop/mcp_socket_bridge.py`, but for two cases: a request of which no byte
//! left is sent again, and a frame that is not the answer always ends the link.

use crate::paths::BridgeKind;
use crate::protocol::DaemonCaller;
use serde_json::{Map, Value};
use std::io::{ErrorKind, Read, Write};
use std::os::unix::io::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub const LINE_LIMIT: usize = 64 * 1024 * 1024;
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(60);
pub const UPSTREAM_DOWN_MSG: &str =
    "chrome upstream session is down; restart browser-mcp before continuing";

const DIAL_ATTEMPTS: usize = 10;
const DIAL_DELAY: Duration = Duration::from_millis(500);
const MAX_ATTEMPTS: usize = 6;

#[derive(Debug)]
pub enum LinkError {
    /// Failed before any byte was written to the socket; safe to retry on a fresh link.
    NotDelivered(String),
    /// No usable answer (write/read/timeout/EOF, or a frame that is not the answer to this
    /// request); delivery is unknown — never retry, and never read from this link again.
    Transport(String),
    /// The daemon answered this request with `ok != true`.
    Rejected(String),
    /// Process received termination signal.
    Interrupted,
}

impl LinkError {
    pub fn message(&self) -> &str {
        match self {
            Self::NotDelivered(m) | Self::Transport(m) | Self::Rejected(m) => m,
            Self::Interrupted => "interrupted",
        }
    }

    pub fn is_transport(&self) -> bool {
        matches!(self, Self::Transport(_))
    }
}

fn sleep_interruptible(duration: Duration, stop: &AtomicBool) -> bool {
    let deadline = Instant::now() + duration;
    loop {
        if stop.load(Ordering::Acquire) {
            return false;
        }
        let now = Instant::now();
        if now >= deadline {
            return true;
        }
        let step = (deadline - now).min(Duration::from_millis(50));
        std::thread::sleep(step);
    }
}

fn poll_fd(fd: i32, events: i16, deadline: Instant, stop: &AtomicBool) -> Result<(), LinkError> {
    loop {
        if stop.load(Ordering::Acquire) {
            return Err(LinkError::Interrupted);
        }
        let now = Instant::now();
        if now >= deadline {
            return Err(LinkError::Transport("socket request timed out".to_string()));
        }
        let remaining_ms = (deadline - now).as_millis().min(i32::MAX as u128) as i32;
        let timeout_ms = remaining_ms.max(1);
        let mut pfd = libc::pollfd {
            fd,
            events,
            revents: 0,
        };
        let rc = unsafe { libc::poll(&mut pfd, 1, timeout_ms) };
        if rc < 0 {
            let err = std::io::Error::last_os_error();
            if err.kind() == ErrorKind::Interrupted {
                continue;
            }
            return Err(LinkError::Transport(err.to_string()));
        }
        if rc == 0 {
            return Err(LinkError::Transport("socket request timed out".to_string()));
        }
        if (pfd.revents & libc::POLLNVAL) != 0 {
            return Err(LinkError::Transport(
                "socket descriptor invalid".to_string(),
            ));
        }
        return Ok(());
    }
}

pub fn dial_unix_socket(
    sock: &Path,
    service_label: &str,
    stop: &AtomicBool,
) -> Result<UnixStream, LinkError> {
    let mut last_err = String::new();
    for attempt in 0..DIAL_ATTEMPTS {
        if stop.load(Ordering::Acquire) {
            return Err(LinkError::Interrupted);
        }
        match UnixStream::connect(sock) {
            Ok(stream) => {
                stream
                    .set_nonblocking(true)
                    .map_err(|e| LinkError::NotDelivered(e.to_string()))?;
                return Ok(stream);
            }
            Err(err)
                if err.kind() == ErrorKind::NotFound
                    || err.kind() == ErrorKind::ConnectionRefused =>
            {
                last_err = err.to_string();
            }
            Err(err) => {
                return Err(LinkError::NotDelivered(format!(
                    "{service_label} not reachable at {}: {err}",
                    sock.display()
                )));
            }
        }
        if attempt + 1 < DIAL_ATTEMPTS && !sleep_interruptible(DIAL_DELAY, stop) {
            return Err(LinkError::Interrupted);
        }
    }
    Err(LinkError::NotDelivered(format!(
        "{service_label} not reachable at {}: {last_err}",
        sock.display()
    )))
}

struct SocketLink {
    stream: UnixStream,
    read_buf: Vec<u8>,
    closed: bool,
    next_id: u64,
    service_label: &'static str,
    timeout: Duration,
    inject_agent_id: AgentIdPolicy,
}

#[derive(Clone)]
pub enum AgentIdPolicy {
    /// Browser wrapper: include `agent_id` only when present.
    OmitWhenNone(Option<String>),
    /// Computer wrapper: always stamp `agent_id` (null when None).
    AlwaysStamp(Option<String>),
}

impl SocketLink {
    fn new(
        stream: UnixStream,
        service_label: &'static str,
        timeout: Duration,
        inject_agent_id: AgentIdPolicy,
    ) -> Self {
        Self {
            stream,
            read_buf: Vec::new(),
            closed: false,
            next_id: 0,
            service_label,
            timeout,
            inject_agent_id,
        }
    }

    fn close(&mut self) {
        if !self.closed {
            self.closed = true;
            let _ = self.stream.shutdown(std::net::Shutdown::Both);
        }
    }

    fn write_all_timed(
        &mut self,
        encoded: &[u8],
        deadline: Instant,
        stop: &AtomicBool,
    ) -> Result<(), LinkError> {
        let fd = self.stream.as_raw_fd();
        let mut data = encoded;
        while !data.is_empty() {
            poll_fd(fd, libc::POLLOUT, deadline, stop)?;
            match self.stream.write(data) {
                Ok(0) => {
                    return Err(LinkError::Transport(format!(
                        "{} closed the connection",
                        self.service_label
                    )));
                }
                Ok(n) => data = &data[n..],
                Err(ref e) if e.kind() == ErrorKind::WouldBlock => continue,
                Err(ref e) if e.kind() == ErrorKind::Interrupted => continue,
                // The daemon restarted while this link was idle: nothing of the request left.
                Err(e) if data.len() == encoded.len() => {
                    return Err(LinkError::NotDelivered(e.to_string()));
                }
                Err(e) => {
                    return Err(LinkError::Transport(e.to_string()));
                }
            }
        }
        Ok(())
    }

    fn read_line_timed(
        &mut self,
        deadline: Instant,
        stop: &AtomicBool,
    ) -> Result<Vec<u8>, LinkError> {
        // Check leftover bytes from an earlier chunk once; subsequent reads scan only new bytes.
        if let Some(pos) = self.read_buf.iter().position(|&b| b == b'\n') {
            let line: Vec<u8> = self.read_buf.drain(..=pos).collect();
            if self.read_buf.is_empty() && self.read_buf.capacity() > 64 * 1024 {
                self.read_buf.shrink_to(0);
            }
            return Ok(line);
        }
        let fd = self.stream.as_raw_fd();
        let mut chunk = vec![0u8; 64 * 1024];
        loop {
            if self.read_buf.len() >= LINE_LIMIT {
                return Err(LinkError::Transport(format!(
                    "{} line exceeded limit ({LINE_LIMIT} bytes)",
                    self.service_label
                )));
            }
            poll_fd(fd, libc::POLLIN, deadline, stop)?;
            match self.stream.read(&mut chunk) {
                Ok(0) => {
                    self.close();
                    if self.read_buf.is_empty() {
                        return Err(LinkError::Transport(format!(
                            "{} closed the connection",
                            self.service_label
                        )));
                    }
                    return Err(LinkError::Transport(format!(
                        "{} closed the connection mid-frame",
                        self.service_label
                    )));
                }
                Ok(n) => {
                    let allowed = LINE_LIMIT.saturating_sub(self.read_buf.len());
                    if let Some(pos) = chunk[..n].iter().position(|&b| b == b'\n') {
                        if pos >= allowed {
                            return Err(LinkError::Transport(format!(
                                "{} line exceeded limit ({LINE_LIMIT} bytes)",
                                self.service_label
                            )));
                        }
                        self.read_buf.extend_from_slice(&chunk[..n]);
                        let line: Vec<u8> = self
                            .read_buf
                            .drain(..self.read_buf.len() - n + pos + 1)
                            .collect();
                        if self.read_buf.is_empty() && self.read_buf.capacity() > 64 * 1024 {
                            self.read_buf.shrink_to(0);
                        }
                        return Ok(line);
                    }
                    if n > allowed {
                        return Err(LinkError::Transport(format!(
                            "{} line exceeded limit ({LINE_LIMIT} bytes)",
                            self.service_label
                        )));
                    }
                    self.read_buf.extend_from_slice(&chunk[..n]);
                }
                Err(ref e) if e.kind() == ErrorKind::WouldBlock => continue,
                Err(ref e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) => {
                    return Err(LinkError::Transport(e.to_string()));
                }
            }
        }
    }

    fn request(
        &mut self,
        mut payload: Map<String, Value>,
        stop: &AtomicBool,
    ) -> Result<Value, LinkError> {
        if self.closed {
            return Err(LinkError::NotDelivered(
                "socket closed before write".to_string(),
            ));
        }
        self.next_id += 1;
        let req_id = self.next_id;
        payload.insert("id".to_string(), Value::from(req_id));
        match &self.inject_agent_id {
            AgentIdPolicy::OmitWhenNone(Some(id)) => {
                payload.insert("agent_id".to_string(), Value::String(id.clone()));
            }
            AgentIdPolicy::OmitWhenNone(None) => {}
            AgentIdPolicy::AlwaysStamp(Some(id)) => {
                payload.insert("agent_id".to_string(), Value::String(id.clone()));
            }
            AgentIdPolicy::AlwaysStamp(None) => {
                payload.insert("agent_id".to_string(), Value::Null);
            }
        }
        let mut encoded = serde_json::to_vec(&Value::Object(payload))
            .map_err(|e| LinkError::NotDelivered(e.to_string()))?;
        encoded.push(b'\n');

        let deadline = Instant::now()
            .checked_add(self.timeout)
            .unwrap_or_else(Instant::now);
        self.write_all_timed(&encoded, deadline, stop)?;
        let line = self.read_line_timed(deadline, stop)?;
        let decoded: Value =
            serde_json::from_slice(&line).map_err(|e| LinkError::Transport(e.to_string()))?;
        let Value::Object(mut resp) = decoded else {
            return Err(LinkError::Transport("expected a JSON object".to_string()));
        };
        let got_id = resp.get("id");
        let id_matches = got_id.and_then(Value::as_u64) == Some(req_id);
        if !id_matches {
            let shown = got_id.map_or_else(|| "None".to_string(), Value::to_string);
            return Err(LinkError::Transport(format!(
                "{} response id {shown} != request {req_id}",
                self.service_label
            )));
        }
        if resp.get("ok") != Some(&Value::Bool(true)) {
            let err_msg = match resp.remove("error") {
                Some(Value::String(s)) => s,
                Some(other) => other.to_string(),
                None => format!("{} error", self.service_label),
            };
            return Err(LinkError::Rejected(err_msg));
        }
        Ok(resp.remove("result").unwrap_or(Value::Null))
    }
}

pub struct ReconnectingLink {
    socket_path: PathBuf,
    kind: BridgeKind,
    timeout: Duration,
    base_delay: Duration,
    rejection_message: Option<&'static str>,
    close_on_any_error: bool,
    inject_agent_id: AgentIdPolicy,
    link: Option<SocketLink>,
    stop: &'static AtomicBool,
}

impl ReconnectingLink {
    pub fn new(
        socket_path: PathBuf,
        kind: BridgeKind,
        agent_id: Option<String>,
        timeout: Duration,
        stop: &'static AtomicBool,
    ) -> Self {
        let (base_delay, rejection_message, close_on_any_error, inject_agent_id) = match kind {
            BridgeKind::Browser => (
                Duration::from_secs(1),
                Some(UPSTREAM_DOWN_MSG),
                false,
                AgentIdPolicy::OmitWhenNone(agent_id),
            ),
            BridgeKind::Computer => (
                Duration::from_millis(500),
                None,
                true,
                AgentIdPolicy::AlwaysStamp(agent_id),
            ),
        };
        Self {
            socket_path,
            kind,
            timeout,
            base_delay,
            rejection_message,
            close_on_any_error,
            inject_agent_id,
            link: None,
            stop,
        }
    }

    pub fn close(&mut self) {
        if let Some(mut link) = self.link.take() {
            link.close();
        }
    }

    fn connect_once(&self) -> Result<SocketLink, LinkError> {
        let stream = dial_unix_socket(&self.socket_path, self.kind.service_label(), self.stop)?;
        Ok(SocketLink::new(
            stream,
            self.kind.service_label(),
            self.timeout,
            self.inject_agent_id.clone(),
        ))
    }

    fn is_retryable_rejection(&self, err: &LinkError) -> bool {
        match (self.rejection_message, err) {
            (Some(needle), LinkError::Rejected(msg)) => msg.contains(needle),
            _ => false,
        }
    }

    fn backoff_delay(&self, attempt: usize) -> Duration {
        self.base_delay.saturating_mul(1u32 << attempt.min(16))
    }
}

impl Drop for ReconnectingLink {
    fn drop(&mut self) {
        self.close();
    }
}

impl DaemonCaller for ReconnectingLink {
    fn call(&mut self, payload: Map<String, Value>) -> Result<Value, String> {
        for attempt in 0..MAX_ATTEMPTS {
            if self.stop.load(Ordering::Acquire) {
                return Err("interrupted".to_string());
            }
            if self.link.as_ref().is_some_and(|l| l.closed) {
                self.close();
            }
            if self.link.is_none() {
                match self.connect_once() {
                    Ok(link) => self.link = Some(link),
                    Err(LinkError::Interrupted) => return Err("interrupted".to_string()),
                    Err(err) => {
                        if attempt + 1 >= MAX_ATTEMPTS {
                            return Err(err.message().to_string());
                        }
                        if !sleep_interruptible(self.backoff_delay(attempt), self.stop) {
                            return Err("interrupted".to_string());
                        }
                        continue;
                    }
                }
            }
            let result = self
                .link
                .as_mut()
                .expect("link just initialized")
                .request(payload.clone(), self.stop);
            match result {
                Ok(value) => return Ok(value),
                Err(LinkError::Interrupted) => {
                    self.close();
                    return Err("interrupted".to_string());
                }
                Err(LinkError::NotDelivered(msg)) => {
                    self.close();
                    if attempt + 1 >= MAX_ATTEMPTS {
                        return Err(msg);
                    }
                    if !sleep_interruptible(self.backoff_delay(attempt), self.stop) {
                        return Err("interrupted".to_string());
                    }
                }
                Err(err) => {
                    if self.is_retryable_rejection(&err) {
                        self.close();
                        if attempt + 1 >= MAX_ATTEMPTS {
                            return Err(err.message().to_string());
                        }
                        if !sleep_interruptible(self.backoff_delay(attempt), self.stop) {
                            return Err("interrupted".to_string());
                        }
                        continue;
                    }
                    if self.close_on_any_error || err.is_transport() {
                        self.close();
                    }
                    return Err(err.message().to_string());
                }
            }
        }
        Err("ReconnectingLink exhausted attempts without returning".to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader};
    use std::os::unix::net::UnixListener;
    use std::sync::atomic::AtomicUsize;
    use std::sync::Arc;
    use std::thread;

    static TEST_STOP: AtomicBool = AtomicBool::new(false);

    fn temp_sock(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("meiva-rb-{}-{name}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        dir.join("s.sock")
    }

    #[test]
    fn browser_retries_upstream_rejection_and_stamps_agent_id() {
        let sock = temp_sock("browser-retry");
        let _ = std::fs::remove_file(&sock);
        let listener = UnixListener::bind(&sock).unwrap();
        let hits = Arc::new(AtomicUsize::new(0));
        let hits_srv = Arc::clone(&hits);
        let srv = thread::spawn(move || {
            for _ in 0..2 {
                let (mut conn, _) = listener.accept().unwrap();
                let mut line = String::new();
                BufReader::new(conn.try_clone().unwrap())
                    .read_line(&mut line)
                    .unwrap();
                let req: Value = serde_json::from_str(&line).unwrap();
                assert_eq!(req["agent_id"], "0198c1a0-0000-7000-8000-000000000007");
                let idx = hits_srv.fetch_add(1, Ordering::SeqCst);
                let reply = if idx == 0 {
                    serde_json::json!({"id": req["id"], "ok": false, "error": UPSTREAM_DOWN_MSG})
                } else {
                    serde_json::json!({"id": req["id"], "ok": true, "result": "ok"})
                };
                writeln!(conn, "{reply}").unwrap();
            }
        });
        let mut link = ReconnectingLink::new(
            sock.clone(),
            BridgeKind::Browser,
            Some("0198c1a0-0000-7000-8000-000000000007".to_string()),
            Duration::from_secs(5),
            &TEST_STOP,
        );
        let mut payload = Map::new();
        payload.insert("method".to_string(), Value::String("call_tool".to_string()));
        payload.insert("agent_id".to_string(), Value::String("spoof".to_string()));
        assert_eq!(link.call(payload).unwrap(), Value::String("ok".to_string()));
        assert_eq!(hits.load(Ordering::SeqCst), 2);
        srv.join().unwrap();
        let _ = std::fs::remove_file(&sock);
        let _ = std::fs::remove_dir(sock.parent().unwrap());
    }

    #[test]
    fn computer_does_not_retry_after_delivery_or_upstream_rejection() {
        let sock = temp_sock("comp-no-retry");
        let _ = std::fs::remove_file(&sock);
        let listener = UnixListener::bind(&sock).unwrap();
        let hits = Arc::new(AtomicUsize::new(0));
        let hits_srv = Arc::clone(&hits);
        let srv = thread::spawn(move || {
            let (mut conn, _) = listener.accept().unwrap();
            let mut line = String::new();
            BufReader::new(conn.try_clone().unwrap())
                .read_line(&mut line)
                .unwrap();
            let req: Value = serde_json::from_str(&line).unwrap();
            assert!(req.get("agent_id").is_some() && req["agent_id"].is_null());
            hits_srv.fetch_add(1, Ordering::SeqCst);
            let reply =
                serde_json::json!({"id": req["id"], "ok": false, "error": UPSTREAM_DOWN_MSG});
            writeln!(conn, "{reply}").unwrap();
        });
        let mut link = ReconnectingLink::new(
            sock.clone(),
            BridgeKind::Computer,
            None,
            Duration::from_secs(5),
            &TEST_STOP,
        );
        let mut payload = Map::new();
        payload.insert("method".to_string(), Value::String("call_tool".to_string()));
        let err = link.call(payload).unwrap_err();
        assert_eq!(err, UPSTREAM_DOWN_MSG);
        assert_eq!(hits.load(Ordering::SeqCst), 1);
        srv.join().unwrap();
        let _ = std::fs::remove_file(&sock);
        let _ = std::fs::remove_dir(sock.parent().unwrap());
    }

    #[test]
    fn half_closed_socket_mid_frame_returns_transport_and_reconnects() {
        let sock = temp_sock("half-close");
        let _ = std::fs::remove_file(&sock);
        let listener = UnixListener::bind(&sock).unwrap();
        let srv = thread::spawn(move || {
            // Connection 1: send truncated frame without newline and close.
            let (mut c1, _) = listener.accept().unwrap();
            let mut line = String::new();
            let _ = BufReader::new(c1.try_clone().unwrap()).read_line(&mut line);
            c1.write_all(br#"{"id":1,"ok":true"#).unwrap();
            drop(c1);

            // Connection 2: answer cleanly.
            let (mut c2, _) = listener.accept().unwrap();
            let mut line2 = String::new();
            let _ = BufReader::new(c2.try_clone().unwrap()).read_line(&mut line2);
            let req: Value = serde_json::from_str(&line2).unwrap();
            writeln!(
                c2,
                "{}",
                serde_json::json!({"id": req["id"], "ok": true, "result": "recovered"})
            )
            .unwrap();
        });
        let mut link = ReconnectingLink::new(
            sock.clone(),
            BridgeKind::Browser,
            None,
            Duration::from_secs(5),
            &TEST_STOP,
        );
        let mut payload = Map::new();
        payload.insert(
            "method".to_string(),
            Value::String("list_tools".to_string()),
        );
        let err = link.call(payload.clone()).unwrap_err();
        assert!(err.contains("mid-frame"), "got: {err}");
        // Next call must immediately reconnect instead of reusing the dead EOF socket.
        assert_eq!(
            link.call(payload).unwrap(),
            Value::String("recovered".to_string())
        );
        srv.join().unwrap();
        let _ = std::fs::remove_file(&sock);
        let _ = std::fs::remove_dir(sock.parent().unwrap());
    }

    type Answer = fn(&Value) -> String;

    /// Serve one connection per script; a script answers one request line after another,
    /// then hangs up; it may also be left early.
    fn serve(sock: &Path, scripts: Vec<Vec<Answer>>) -> thread::JoinHandle<()> {
        let _ = std::fs::remove_file(sock);
        let listener = UnixListener::bind(sock).unwrap();
        thread::spawn(move || {
            for script in scripts {
                let (mut conn, _) = listener.accept().unwrap();
                let mut lines = BufReader::new(conn.try_clone().unwrap()).lines();
                for answer in script {
                    let Some(line) = lines.next() else { break };
                    let req: Value = serde_json::from_str(&line.unwrap()).unwrap();
                    conn.write_all(answer(&req).as_bytes()).unwrap();
                }
            }
        })
    }

    fn echo(req: &Value) -> String {
        let reply = serde_json::json!({"id": req["id"], "ok": true, "result": req["tool"]});
        format!("{reply}\n")
    }

    fn call(link: &mut ReconnectingLink, tool: &str) -> Result<Value, String> {
        let mut payload = Map::new();
        payload.insert("tool".to_string(), Value::from(tool));
        link.call(payload)
    }

    fn link_to(sock: &Path, kind: BridgeKind) -> ReconnectingLink {
        let timeout = Duration::from_secs(5);
        ReconnectingLink::new(sock.to_path_buf(), kind, None, timeout, &TEST_STOP)
    }

    #[test]
    fn a_call_after_the_daemon_restarted_is_delivered_to_the_new_one() {
        for (name, kind) in [
            ("restart-b", BridgeKind::Browser),
            ("restart-c", BridgeKind::Computer),
        ] {
            let sock = temp_sock(name);
            let old = serve(&sock, vec![vec![echo]]);
            let mut link = link_to(&sock, kind);
            assert_eq!(call(&mut link, "first"), Ok(Value::from("first")));
            old.join().unwrap();
            let new = serve(&sock, vec![vec![echo]]);
            assert_eq!(call(&mut link, "second"), Ok(Value::from("second")));
            new.join().unwrap();
            let _ = std::fs::remove_dir_all(sock.parent().unwrap());
        }
    }

    #[test]
    fn a_frame_that_is_not_the_answer_ends_the_link_and_not_the_next_call() {
        let strays: [Answer; 3] = [
            |req| format!("{{\"id\":0,\"ok\":true}}\n{}", echo(req)),
            |req| format!("not json\n{}", echo(req)),
            |req| format!("[]\n{}", echo(req)),
        ];
        for stray in strays {
            let sock = temp_sock("stray");
            let srv = serve(&sock, vec![vec![stray, echo], vec![echo]]);
            let mut link = link_to(&sock, BridgeKind::Browser);
            assert!(call(&mut link, "first").is_err());
            assert_eq!(call(&mut link, "second"), Ok(Value::from("second")));
            srv.join().unwrap();
            let _ = std::fs::remove_dir_all(sock.parent().unwrap());
        }
    }

    #[test]
    fn oversized_socket_response_is_rejected_without_oom() {
        let sock = temp_sock("huge-resp");
        let _ = std::fs::remove_file(&sock);
        let listener = UnixListener::bind(&sock).unwrap();
        let srv = thread::spawn(move || {
            let (mut conn, _) = listener.accept().unwrap();
            let mut line = String::new();
            let _ = BufReader::new(conn.try_clone().unwrap()).read_line(&mut line);
            let chunk = vec![b'a'; 64 * 1024];
            for _ in 0..((LINE_LIMIT / chunk.len()) + 2) {
                if conn.write_all(&chunk).is_err() {
                    break;
                }
            }
        });
        let mut link = ReconnectingLink::new(
            sock.clone(),
            BridgeKind::Browser,
            None,
            Duration::from_secs(30),
            &TEST_STOP,
        );
        let mut payload = Map::new();
        payload.insert(
            "method".to_string(),
            Value::String("list_tools".to_string()),
        );
        let err = link.call(payload).unwrap_err();
        assert!(err.contains("exceeded limit"), "got: {err}");
        link.close();
        srv.join().unwrap();
        let _ = std::fs::remove_file(&sock);
        let _ = std::fs::remove_dir(sock.parent().unwrap());
    }
}
