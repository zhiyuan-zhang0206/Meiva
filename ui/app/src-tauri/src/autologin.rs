//! Native login — exchange the host-local access token for a short-lived
//! session cookie without exposing the token to remote web code.
//!
//! Desktop reads its unified access token from `<host_home>/meiva.token`; Android passes
//! a token held by its Keystore plugin. In both cases Rust presents the token
//! to the gateway as the bearer of `POST /api/auth/login` together with the
//! console's `X-Meiva-Browser-Origin` and `Origin` headers, installs only the
//! resulting HTTP-only cookie in the webview store, and loads the console
//! after a successful exchange.

#[cfg(all(desktop, unix))]
use std::io::Read;
#[cfg(all(desktop, unix))]
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
#[cfg(desktop)]
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use reqwest::blocking::Client;
use reqwest::header::{ORIGIN, SET_COOKIE};
use reqwest::redirect::Policy;
use reqwest::StatusCode;
use tauri::webview::{cookie, Cookie};
#[cfg(target_os = "android")]
use tauri::AppHandle;
use tauri::Url;
#[cfg(desktop)]
use tauri::WebviewWindow;

#[cfg(desktop)]
use crate::host_home::host_home;
use crate::origins::Endpoints;

/// Unified name of the host's bearer token file, owned by `meiva_meta_harness/host/host_bootstrap.py`.
#[cfg(desktop)]
const MEIVA_TOKEN_FILE_NAME: &str = "meiva.token";

/// Size limit shared with `host_runtime.config.read_local_token`.
#[cfg(desktop)]
const MAX_TOKEN_FILE_BYTES: u64 = 1024;

/// The browser-origin header the host's browser session gate requires.
const BROWSER_ORIGIN_HEADER: &str = "X-Meiva-Browser-Origin";

/// Bounds one native login, its retries included, so a stalled gateway cannot hold the window.
const LOGIN_TIMEOUT: Duration = Duration::from_secs(10);

/// The waits before each retry of a login the gateway could not answer. They ride out a gateway
/// that is restarting; a longer outage is waited out by the console, which reports back when the
/// host answers again (`scripts/sign-in.js`).
const RETRY_DELAYS: &[Duration] = &[
    Duration::from_millis(500),
    Duration::from_secs(1),
    Duration::from_secs(2),
];

/// A login failure that is safe to report without exposing the token.
#[derive(Debug)]
pub enum LoginError {
    /// The gateway received the token as a bearer and explicitly rejected it.
    Rejected,
    /// The gateway gave no answer about the token: a transport failure or a 5xx. Only this is
    /// worth another try.
    Unavailable(String),
    /// Another try would fail the same way: a refused origin, an unusable reply, or a cookie the
    /// webview store did not take.
    Failed(String),
}

impl LoginError {
    /// User-safe command error text; no variant carries the submitted token.
    pub fn message(&self) -> String {
        match self {
            Self::Rejected => "AUTH_FAILED: the gateway rejected the access token".to_string(),
            Self::Unavailable(message) | Self::Failed(message) => message.clone(),
        }
    }
}

/// Exchange `token` for a session cookie and install it into `window`.
///
/// The entry flow installs the cookie before navigating.
#[cfg(desktop)]
pub fn login(window: &WebviewWindow, endpoints: &Endpoints, token: &str) -> Result<(), LoginError> {
    let cookie = session_cookie(endpoints, token)?;
    window
        .set_cookie(cookie)
        .map_err(|err| LoginError::Failed(format!("could not install session cookie: {err}")))
}

/// Exchange `token` for a session cookie and install it through Android's
/// `CookieManager`, which is the WebView store the console actually reads.
#[cfg(target_os = "android")]
pub async fn login(app: &AppHandle, endpoints: &Endpoints, token: &str) -> Result<(), LoginError> {
    let target = endpoints.clone();
    let token = token.to_string();
    let cookie = tauri::async_runtime::spawn_blocking(move || session_cookie(&target, &token))
        .await
        .map_err(|err| LoginError::Failed(format!("native login task failed: {err}")))??;
    crate::android::install_session_cookie_async(app, endpoints.entry.as_str(), cookie.to_string())
        .await
        .map_err(LoginError::Failed)
}

/// Exchange `token` for the session cookie of the console at `endpoints`.
pub(crate) fn session_cookie(
    endpoints: &Endpoints,
    token: &str,
) -> Result<Cookie<'static>, LoginError> {
    let origin = browser_origin(&endpoints.entry)?;
    login_cookie(&endpoints.entry, &origin, token, RETRY_DELAYS)
}

/// The canonical `scheme://host[:port]` origin of the console page.
fn browser_origin(url: &Url) -> Result<String, LoginError> {
    if !matches!(url.scheme(), "http" | "https") {
        return Err(LoginError::Failed(
            "the console URL must use http or https".to_string(),
        ));
    }
    Ok(url.origin().ascii_serialization())
}

/// The gateway URL of `path`.
fn endpoint(gateway: &Url, path: &str) -> Result<Url, LoginError> {
    gateway
        .join(path)
        .map_err(|err| LoginError::Failed(format!("invalid gateway login URL: {err}")))
}

/// Exchange the access token for a session cookie, trying again after each of `retry_delays`
/// while the gateway is [`LoginError::Unavailable`] and [`LOGIN_TIMEOUT`] leaves time for it.
fn login_cookie(
    gateway: &Url,
    browser_origin: &str,
    token: &str,
    retry_delays: &[Duration],
) -> Result<Cookie<'static>, LoginError> {
    let deadline = Instant::now() + LOGIN_TIMEOUT;
    let time_left = || deadline.saturating_duration_since(Instant::now());
    let mut result = request_cookie(gateway, browser_origin, token, LOGIN_TIMEOUT);
    for delay in retry_delays {
        let Err(LoginError::Unavailable(message)) = &result else {
            break;
        };
        if time_left() <= *delay {
            break;
        }
        log::warn!("native login will be retried in {delay:?}: {message}");
        std::thread::sleep(*delay);
        // A sleep may overrun, and a request needs time to be answered in.
        let timeout = time_left();
        if timeout.is_zero() {
            break;
        }
        result = request_cookie(gateway, browser_origin, token, timeout);
    }
    result
}

/// Send one `POST /api/auth/login`.
///
/// The token travels only as the bearer header. The browser-origin headers
/// tell the host which configured browser entry this native login represents.
fn request_cookie(
    gateway: &Url,
    browser_origin: &str,
    token: &str,
    timeout: Duration,
) -> Result<Cookie<'static>, LoginError> {
    let client = Client::builder()
        .timeout(timeout)
        // Never follow a redirect with the access token in a request header.
        // The configured gateway endpoint itself must answer the login.
        .redirect(Policy::none())
        .build()
        .map_err(|err| LoginError::Failed(format!("could not build login client: {err}")))?;
    let url = endpoint(gateway, "/api/auth/login")?;
    let response = client
        .post(url.as_str())
        .header(BROWSER_ORIGIN_HEADER, browser_origin)
        .header(ORIGIN, browser_origin)
        .bearer_auth(token)
        .send()
        .map_err(|err| LoginError::Unavailable(format!("gateway login request failed: {err}")))?;
    let status = response.status();
    if status == StatusCode::UNAUTHORIZED {
        return Err(LoginError::Rejected);
    }
    if status.is_server_error() {
        return Err(LoginError::Unavailable(format!(
            "gateway could not answer the login ({status})"
        )));
    }
    if !status.is_success() {
        return Err(LoginError::Failed(format!(
            "gateway refused the login ({status})"
        )));
    }
    let header = response
        .headers()
        .get(SET_COOKIE)
        .ok_or_else(|| LoginError::Failed("gateway login returned no session cookie".to_string()))?
        .to_str()
        .map_err(|_| LoginError::Failed("gateway login returned a non-text cookie".to_string()))?;
    cookie_for_gateway(header, gateway)
}

/// Attach the response cookie to the gateway's exact host before handing it to
/// the native webview store. WebKit and WebView2 distinguish an exact domain
/// (`gateway.example`) from a subdomain-matching one (`.gateway.example`); the
/// URL host can never carry that leading dot. Cookie domains contain no port.
fn cookie_for_gateway(header: &str, gateway: &Url) -> Result<Cookie<'static>, LoginError> {
    let host = gateway
        .host_str()
        .ok_or_else(|| LoginError::Failed("gateway URL has no host".to_string()))?;
    let parsed = cookie::Cookie::parse(header.to_string())
        .map_err(|err| LoginError::Failed(format!("gateway returned an invalid cookie: {err}")))?;
    let mut builder =
        cookie::Cookie::build((parsed.name().to_string(), parsed.value().to_string()))
            .domain(host.to_string())
            .path(parsed.path().unwrap_or("/").to_string());
    if let Some(value) = parsed.http_only() {
        builder = builder.http_only(value);
    }
    if let Some(value) = parsed.secure() {
        builder = builder.secure(value);
    }
    if let Some(value) = parsed.same_site() {
        builder = builder.same_site(value);
    }
    if let Some(value) = parsed.max_age() {
        builder = builder.max_age(value);
    }
    Ok(builder.build().into_owned())
}

/// The unified `<host_home>/meiva.token` path, or `None` when this machine has
/// no local host config.
#[cfg(desktop)]
fn token_file_from_host_json(host_home: &Path) -> Result<Option<PathBuf>, String> {
    let config_path = host_home.join("host.json");
    let raw = match std::fs::read(&config_path) {
        Ok(raw) => raw,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(err) => {
            return Err(format!("cannot read {}: {err}", config_path.display()));
        }
    };
    let document: serde_json::Value = serde_json::from_slice(&raw)
        .map_err(|err| format!("{} is not valid JSON: {err}", config_path.display()))?;
    if !document.is_object() {
        return Err(format!("{} is not a JSON object", config_path.display()));
    }
    Ok(Some(host_home.join(MEIVA_TOKEN_FILE_NAME)))
}

#[cfg(all(desktop, unix))]
fn current_uid() -> u32 {
    // SAFETY: geteuid takes no arguments and has no memory to manage.
    unsafe { libc::geteuid() }
}

/// Read a host local token file with the host runtime's checks: an absolute
/// path inside the host home, a regular non-symlink file owned by the user
/// with no group or other permission bits, at most 1 KiB, and a 32-256
/// character URL-safe token. The value never appears in an error.
#[cfg(desktop)]
fn read_local_token_file(host_home: &Path, path: &Path, uid: u32) -> Result<String, String> {
    #[cfg(not(unix))]
    {
        let _ = (host_home, path, uid);
        return Err(format!(
            "local token file cannot be read on this platform: {}",
            path.display()
        ));
    }
    #[cfg(unix)]
    {
        use std::fs::OpenOptions;

        if !path.is_absolute() {
            return Err(format!(
                "local token file path must be absolute: {}",
                path.display()
            ));
        }
        let info = match std::fs::symlink_metadata(path) {
            Ok(info) => info,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                return Err(format!(
                    "local token file does not exist: {}",
                    path.display()
                ));
            }
            Err(err) => {
                return Err(format!(
                    "cannot inspect local token file {}: {err}",
                    path.display()
                ));
            }
        };
        if info.file_type().is_symlink() {
            return Err(format!(
                "local token file must not be a symlink: {}",
                path.display()
            ));
        }
        if !info.file_type().is_file() {
            return Err(format!(
                "local token file must be a regular file: {}",
                path.display()
            ));
        }
        let resolved = std::fs::canonicalize(path)
            .map_err(|_| format!("local token file cannot be resolved: {}", path.display()))?;
        let resolved_home = std::fs::canonicalize(host_home).map_err(|err| {
            format!(
                "cannot resolve the host home {}: {err}",
                host_home.display()
            )
        })?;
        if !resolved.starts_with(&resolved_home) {
            return Err(format!(
                "local token file must stay inside the host home: {}",
                path.display()
            ));
        }
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)
            .map_err(|err| format!("cannot open local token file {}: {err}", path.display()))?;
        let opened = file
            .metadata()
            .map_err(|err| format!("cannot inspect local token file {}: {err}", path.display()))?;
        if !opened.file_type().is_file() {
            return Err(format!(
                "local token file must be a regular file: {}",
                path.display()
            ));
        }
        if opened.mode() & 0o077 != 0 {
            return Err(format!(
                "local token file must be private to its owner: {}",
                path.display()
            ));
        }
        if opened.uid() != uid {
            return Err(format!(
                "local token file must be owned by the host user: {}",
                path.display()
            ));
        }
        let mut raw = Vec::new();
        let mut limited = file.take(MAX_TOKEN_FILE_BYTES + 1);
        limited
            .read_to_end(&mut raw)
            .map_err(|err| format!("cannot read local token file {}: {err}", path.display()))?;
        if raw.len() as u64 > MAX_TOKEN_FILE_BYTES {
            return Err(format!("local token file is too large: {}", path.display()));
        }
        let text = std::str::from_utf8(&raw)
            .map_err(|_| format!("local token file is not ASCII text: {}", path.display()))?;
        if !text.is_ascii() {
            return Err(format!(
                "local token file is not ASCII text: {}",
                path.display()
            ));
        }
        let token = text.trim();
        let valid = (32..=256).contains(&token.len())
            && token
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-');
        if !valid {
            return Err(format!(
                "local token must be 32 to 256 URL-safe characters: {}",
                path.display()
            ));
        }
        Ok(token.to_string())
    }
}

#[cfg(desktop)]
fn local_token_in(host_home: &Path) -> Result<Option<String>, String> {
    let Some(path) = token_file_from_host_json(host_home)? else {
        return Ok(None);
    };
    #[cfg(unix)]
    {
        read_local_token_file(host_home, &path, current_uid()).map(Some)
    }
    #[cfg(not(unix))]
    {
        read_local_token_file(host_home, &path, 0).map(Some)
    }
}

/// Read the desktop access token from `<host_home>/meiva.token` when this machine
/// has a local `host.json`.
///
/// `None` means this machine has no local host config. A named token file that
/// is missing, unreadable or malformed is refused with an error log. The value
/// is never logged.
#[cfg(desktop)]
pub fn local_token() -> Option<String> {
    match host_home().and_then(|home| local_token_in(&home)) {
        Ok(token) => token,
        Err(err) => {
            log::error!("desktop auto-login token refused: {err}");
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use std::io::{Read, Write};
    use std::net::TcpListener;
    #[cfg(desktop)]
    use std::os::unix::fs::PermissionsExt;
    #[cfg(desktop)]
    use std::path::{Path, PathBuf};
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    use super::{browser_origin, cookie_for_gateway, login_cookie, LoginError, LOGIN_TIMEOUT};
    #[cfg(desktop)]
    use super::{current_uid, local_token_in, read_local_token_file};
    use tauri::webview::cookie::SameSite;
    use tauri::webview::Cookie;
    use tauri::Url;

    #[cfg(desktop)]
    const TOKEN: &str = "fixture-local-token-aaaaaaaaaaaaaaaaaaaa";

    #[cfg(desktop)]
    struct TempHost {
        root: PathBuf,
    }

    #[cfg(desktop)]
    impl TempHost {
        fn new(name: &str) -> Self {
            let root = std::env::temp_dir()
                .join(format!("meiva-app-autologin-{name}-{}", std::process::id()));
            let _ = std::fs::remove_dir_all(&root);
            std::fs::create_dir_all(&root).expect("create temp host");
            Self { root }
        }

        fn path(&self) -> &Path {
            &self.root
        }

        fn write_host_json(&self, text: &str) {
            std::fs::write(self.root.join("host.json"), text).expect("write host.json");
        }

        fn write_file(&self, relative: &str, raw: &[u8], mode: u32) -> PathBuf {
            let path = self.root.join(relative);
            if let Some(parent) = path.parent() {
                std::fs::create_dir_all(parent).expect("create file parent");
            }
            std::fs::write(&path, raw).expect("write file");
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(mode))
                .expect("set file mode");
            path
        }
    }

    #[cfg(desktop)]
    impl Drop for TempHost {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    #[cfg(desktop)]
    #[test]
    fn reads_the_unified_meiva_token_file_when_host_json_exists() {
        let host = TempHost::new("default-token");
        host.write_host_json("{}");
        host.write_file("meiva.token", format!("{TOKEN}\n").as_bytes(), 0o600);
        assert_eq!(local_token_in(host.path()).unwrap().as_deref(), Some(TOKEN));
    }

    #[cfg(desktop)]
    #[test]
    fn a_machine_without_host_json_has_no_local_token() {
        let host = TempHost::new("no-host-config");
        assert_eq!(local_token_in(host.path()).unwrap(), None);
    }

    #[cfg(desktop)]
    #[test]
    fn malformed_host_json_is_refused() {
        for text in ["not json", "[]"] {
            let host = TempHost::new("bad-host-config");
            host.write_host_json(text);
            let err = local_token_in(host.path()).unwrap_err();
            assert!(!err.contains(TOKEN), "{err}");
        }
    }

    #[cfg(desktop)]
    #[test]
    fn a_missing_token_file_is_refused() {
        let host = TempHost::new("missing-token");
        host.write_host_json("{}");
        let err = local_token_in(host.path()).unwrap_err();
        assert!(err.contains("does not exist"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn a_symlinked_token_file_is_refused() {
        let host = TempHost::new("symlink-token");
        host.write_host_json("{}");
        let target = host.write_file("target", TOKEN.as_bytes(), 0o600);
        std::os::unix::fs::symlink(&target, host.path().join("meiva.token"))
            .expect("create symlink");
        let err = local_token_in(host.path()).unwrap_err();
        assert!(err.contains("symlink"), "{err}");
        assert!(!err.contains(TOKEN), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn a_token_file_must_be_private_and_owned_by_the_host_user() {
        let host = TempHost::new("token-permissions");
        let path = host.write_file("meiva.token", TOKEN.as_bytes(), 0o644);
        let err = read_local_token_file(host.path(), &path, current_uid()).unwrap_err();
        assert!(err.contains("private to its owner"), "{err}");
        assert!(!err.contains(TOKEN), "{err}");
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
            .expect("set token mode");
        let err =
            read_local_token_file(host.path(), &path, current_uid().wrapping_add(1)).unwrap_err();
        assert!(err.contains("owned by the host user"), "{err}");
        assert!(!err.contains(TOKEN), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn a_token_file_must_hold_a_bounded_url_safe_token() {
        let host = TempHost::new("token-format");
        for raw in [
            b"too-short".as_slice(),
            b"fixture-local-token-with-bad-char!-aaaaaaaa".as_slice(),
            &[b'a'; 257][..],
        ] {
            let path = host.write_file("meiva.token", raw, 0o600);
            let err = read_local_token_file(host.path(), &path, current_uid()).unwrap_err();
            assert!(err.contains("32 to 256 URL-safe"), "{err}");
        }
        let path = host.write_file("meiva.token", b"\xff\xfe", 0o600);
        let err = read_local_token_file(host.path(), &path, current_uid()).unwrap_err();
        assert!(err.contains("not ASCII text"), "{err}");
        let oversized: Vec<u8> = std::iter::repeat_n(b'a', 1025).collect();
        let path = host.write_file("meiva.token", &oversized, 0o600);
        let err = read_local_token_file(host.path(), &path, current_uid()).unwrap_err();
        assert!(err.contains("too large"), "{err}");
    }

    fn header_value<'a>(request: &'a str, name: &str) -> Option<&'a str> {
        request.lines().skip(1).find_map(|line| {
            let (key, value) = line.split_once(':')?;
            key.trim().eq_ignore_ascii_case(name).then(|| value.trim())
        })
    }

    const SESSION: &str = "200 OK\r\nSet-Cookie: meiva-node-session-test=session-token; Path=/api; HttpOnly; SameSite=Strict";
    const NO_WAIT: &[Duration] = &[Duration::ZERO; 3];

    /// A local gateway that gives `answers` in order, each a status line and optional headers,
    /// and repeats the last one. An empty answer drops the connection.
    struct Gateway {
        url: Url,
        requests: Arc<Mutex<Vec<String>>>,
    }

    impl Gateway {
        fn start(answers: &'static [&'static str]) -> Self {
            let listener = TcpListener::bind("127.0.0.1:0").expect("bind test server");
            let address = listener.local_addr().expect("test server address");
            let requests = Arc::new(Mutex::new(Vec::new()));
            let seen = Arc::clone(&requests);
            std::thread::spawn(move || {
                for (index, stream) in listener.incoming().enumerate() {
                    let mut stream = stream.expect("accept login request");
                    stream
                        .set_read_timeout(Some(Duration::from_secs(5)))
                        .expect("set read timeout");
                    let mut raw = Vec::new();
                    let mut buf = [0u8; 1024];
                    while !raw.windows(4).any(|window| window == b"\r\n\r\n") {
                        match stream.read(&mut buf).expect("read login request") {
                            0 => break,
                            read => raw.extend_from_slice(&buf[..read]),
                        }
                    }
                    let request = String::from_utf8(raw).expect("request is UTF-8");
                    seen.lock().expect("requests lock").push(request);
                    let answer = answers[index.min(answers.len() - 1)];
                    if !answer.is_empty() {
                        let _ = write!(
                            stream,
                            "HTTP/1.1 {answer}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                        );
                    }
                }
            });
            Self {
                url: Url::parse(&format!("http://{address}/")).expect("test gateway URL"),
                requests,
            }
        }

        fn login(&self, retry_delays: &[Duration]) -> Result<Cookie<'static>, LoginError> {
            let origin = browser_origin(&self.url).expect("browser origin");
            login_cookie(&self.url, &origin, TOKEN, retry_delays)
        }

        fn requests(&self) -> Vec<String> {
            self.requests.lock().expect("requests lock").clone()
        }
    }

    #[test]
    fn login_posts_the_token_as_bearer_with_the_browser_origin() {
        let gateway = Gateway::start(&[SESSION]);
        let cookie = gateway.login(NO_WAIT).unwrap();
        let origin = browser_origin(&gateway.url).unwrap();
        let requests = gateway.requests();
        let [request] = requests.as_slice() else {
            panic!("expected one request: {requests:#?}");
        };
        assert!(
            request.starts_with("POST /api/auth/login HTTP/1.1\r\n"),
            "{request}"
        );
        assert_eq!(
            header_value(request, "authorization"),
            Some(format!("Bearer {TOKEN}").as_str())
        );
        assert_eq!(
            header_value(request, "x-meiva-browser-origin"),
            Some(origin.as_str())
        );
        assert_eq!(header_value(request, "origin"), Some(origin.as_str()));
        assert_eq!(cookie.name(), "meiva-node-session-test");
        assert_eq!(cookie.value(), "session-token");
        assert_eq!(cookie.domain(), gateway.url.host_str());
    }

    #[test]
    fn a_login_survives_a_gateway_that_is_restarting() {
        let gateway = Gateway::start(&["", "502 Bad Gateway", "503 Service Unavailable", SESSION]);
        let cookie = gateway.login(NO_WAIT).unwrap();
        assert_eq!(cookie.value(), "session-token");
        assert_eq!(gateway.requests().len(), 4);
    }

    #[test]
    fn an_unavailable_gateway_is_given_up_after_the_last_retry() {
        let gateway = Gateway::start(&["503 Service Unavailable"]);
        let err = gateway.login(NO_WAIT).unwrap_err();
        assert!(matches!(err, LoginError::Unavailable(_)), "{err:?}");
        assert!(err.message().contains("503"), "{err:?}");
        assert_eq!(gateway.requests().len(), 1 + NO_WAIT.len());
    }

    #[test]
    fn a_retry_that_does_not_fit_the_login_timeout_is_not_waited_for() {
        let gateway = Gateway::start(&["503 Service Unavailable"]);
        let err = gateway.login(&[LOGIN_TIMEOUT]).unwrap_err();
        assert!(matches!(err, LoginError::Unavailable(_)), "{err:?}");
        assert_eq!(gateway.requests().len(), 1);
    }

    #[test]
    fn a_rejected_token_is_never_presented_again() {
        let gateway = Gateway::start(&["401 Unauthorized", SESSION]);
        let err = gateway.login(NO_WAIT).unwrap_err();
        assert!(matches!(err, LoginError::Rejected), "{err:?}");
        assert_eq!(gateway.requests().len(), 1);

        let gateway = Gateway::start(&["503 Service Unavailable", "401 Unauthorized", SESSION]);
        let err = gateway.login(NO_WAIT).unwrap_err();
        assert!(matches!(err, LoginError::Rejected), "{err:?}");
        assert_eq!(gateway.requests().len(), 2);
    }

    #[test]
    fn a_refused_origin_or_missing_cookie_is_not_retried() {
        for answers in [&["403 Forbidden", SESSION], &["200 OK", SESSION]] {
            let gateway = Gateway::start(answers);
            let err = gateway.login(NO_WAIT).unwrap_err();
            assert!(matches!(err, LoginError::Failed(_)), "{err:?}");
            assert_eq!(gateway.requests().len(), 1);
        }
    }

    #[test]
    fn gateway_cookie_keeps_security_flags_and_gets_the_gateway_domain() {
        let gateway = Url::parse("https://meiva.example.com:8290/").unwrap();
        let cookie = cookie_for_gateway(
            "meiva_session=token; HttpOnly; SameSite=Lax; Secure; Path=/; Max-Age=604800",
            &gateway,
        )
        .unwrap();
        assert_eq!(cookie.name(), "meiva_session");
        assert_eq!(cookie.value(), "token");
        assert_eq!(cookie.domain(), Some("meiva.example.com"));
        assert!(!cookie.domain().unwrap().starts_with('.'));
        assert_eq!(cookie.path(), Some("/"));
        assert_eq!(cookie.http_only(), Some(true));
        assert_eq!(cookie.secure(), Some(true));
        assert_eq!(cookie.same_site(), Some(SameSite::Lax));
        assert_eq!(
            cookie.max_age().map(|age| age.whole_seconds()),
            Some(604_800)
        );
    }
}
