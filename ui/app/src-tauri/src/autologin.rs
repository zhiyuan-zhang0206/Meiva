//! Native login — exchange the host-local access token for a short-lived
//! session cookie without exposing the token to remote web code.
//!
//! Desktop reads its local access token from the host's `host.json`
//! `local_token_file` (default `<host_home>/host-local.token`); Android passes
//! a token held by its Keystore plugin. In both cases Rust presents the token
//! to the gateway as the bearer of `POST /api/auth/login` together with the
//! console's `X-Meiva-Browser-Origin` and `Origin` headers, installs only the
//! resulting HTTP-only cookie in the webview store, and loads the console
//! after a successful exchange.

#[cfg(desktop)]
use std::env;
#[cfg(all(desktop, unix))]
use std::io::Read;
#[cfg(all(desktop, unix))]
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
#[cfg(desktop)]
use std::path::{Path, PathBuf};
use std::time::Duration;

use reqwest::blocking::Client;
use reqwest::header::{ORIGIN, SET_COOKIE};
use reqwest::redirect::Policy;
use tauri::webview::{cookie, Cookie};
#[cfg(target_os = "android")]
use tauri::AppHandle;
use tauri::{Url, WebviewWindow};

use crate::urls::Endpoints;

/// Default name of the host's local token file, owned by `base/host/host_bootstrap.py`.
#[cfg(desktop)]
const LOCAL_TOKEN_FILE_NAME: &str = "host-local.token";

/// Size limit shared with `host_runtime.config.read_local_token`.
#[cfg(desktop)]
const MAX_TOKEN_FILE_BYTES: u64 = 1024;

/// The browser-origin header the host's browser session gate requires.
const BROWSER_ORIGIN_HEADER: &str = "X-Meiva-Browser-Origin";

/// Keep a stalled gateway from pinning the native login helper indefinitely.
const LOGIN_TIMEOUT: Duration = Duration::from_secs(10);

/// A login failure that is safe to report without exposing the token.
#[derive(Debug)]
pub enum LoginError {
    /// The gateway received the token as a bearer and explicitly rejected it.
    Rejected,
    /// Transport, protocol, or cookie-installation failure.
    Unavailable(String),
}

#[cfg(target_os = "android")]
impl LoginError {
    /// User-safe command error text; no variant carries the submitted token.
    pub fn message(&self) -> String {
        match self {
            Self::Rejected => "AUTH_FAILED: the gateway rejected the access token".to_string(),
            Self::Unavailable(message) => message.clone(),
        }
    }
}

/// Start one native login attempt and reload the console if it succeeds.
///
/// Startup callers intentionally do not retry failures: a rejected stored
/// token must fall back to the regular console login instead of risking the
/// gateway's brute-force protections.
#[cfg(desktop)]
pub fn start(window: WebviewWindow, endpoints: Endpoints, token: String) {
    std::thread::spawn(move || match login(&window, &endpoints, &token) {
        Ok(()) => {
            if let Err(err) = window.navigate(endpoints.entry) {
                log::error!("could not reload the console after auto-login: {err}");
            }
        }
        Err(LoginError::Rejected) => {
            log::warn!("stored auto-login token was rejected; showing the console login");
        }
        Err(LoginError::Unavailable(err)) => log::warn!("native auto-login unavailable: {err}"),
    });
}

/// Exchange `token` for a session cookie and install it into `window`.
///
/// This intentionally leaves navigation to the caller: onboarding needs to
/// persist a Keystore token only after the cookie exchange has succeeded,
/// while startup reloads the already-created console window afterwards.
#[cfg(desktop)]
pub fn login(window: &WebviewWindow, endpoints: &Endpoints, token: &str) -> Result<(), LoginError> {
    let origin = browser_origin(&endpoints.entry)?;
    let cookie = login_cookie(&endpoints.gateway, &origin, token)?;
    window
        .set_cookie(cookie)
        .map_err(|err| LoginError::Unavailable(format!("could not install session cookie: {err}")))
}

/// Start one Android native login attempt through the platform cookie store.
#[cfg(target_os = "android")]
pub fn start(app: AppHandle, window: WebviewWindow, endpoints: Endpoints, token: String) {
    tauri::async_runtime::spawn(async move {
        match login(&app, &endpoints, &token).await {
            Ok(()) => {
                if let Err(err) = window.navigate(endpoints.entry) {
                    log::error!("could not reload the console after auto-login: {err}");
                }
            }
            Err(LoginError::Rejected) => {
                log::warn!("stored auto-login token was rejected; showing the console login");
            }
            Err(LoginError::Unavailable(err)) => {
                log::warn!("native auto-login unavailable: {err}");
            }
        }
    });
}

/// Exchange `token` for a session cookie and install it through Android's
/// `CookieManager`, which is the WebView store the console actually reads.
#[cfg(target_os = "android")]
pub async fn login(app: &AppHandle, endpoints: &Endpoints, token: &str) -> Result<(), LoginError> {
    let gateway = endpoints.gateway.clone();
    let origin = browser_origin(&endpoints.entry)?;
    let token = token.to_string();
    let cookie =
        tauri::async_runtime::spawn_blocking(move || login_cookie(&gateway, &origin, &token))
            .await
            .map_err(|err| LoginError::Unavailable(format!("native login task failed: {err}")))??;
    crate::android::install_session_cookie_async(
        app,
        endpoints.gateway.as_str(),
        cookie.to_string(),
    )
    .await
    .map_err(LoginError::Unavailable)
}

/// The canonical `scheme://host[:port]` origin of the console page.
fn browser_origin(url: &Url) -> Result<String, LoginError> {
    if !matches!(url.scheme(), "http" | "https") {
        return Err(LoginError::Unavailable(
            "the console URL must use http or https".to_string(),
        ));
    }
    Ok(url.origin().ascii_serialization())
}

/// The gateway URL of `path`.
fn endpoint(gateway: &Url, path: &str) -> Result<Url, LoginError> {
    gateway
        .join(path)
        .map_err(|err| LoginError::Unavailable(format!("invalid gateway login URL: {err}")))
}

/// Exchange the access token for a session cookie with `POST /api/auth/login`.
///
/// The token travels only as the bearer header. The browser-origin headers
/// tell the host which configured browser entry this native login represents.
fn login_cookie(
    gateway: &Url,
    browser_origin: &str,
    token: &str,
) -> Result<Cookie<'static>, LoginError> {
    let client = Client::builder()
        .timeout(LOGIN_TIMEOUT)
        // Never follow a redirect with the access token in a request header.
        // The configured gateway endpoint itself must answer the login.
        .redirect(Policy::none())
        .build()
        .map_err(|err| LoginError::Unavailable(format!("could not build login client: {err}")))?;
    let url = endpoint(gateway, "/api/auth/login")?;
    let response = client
        .post(url.as_str())
        .header(BROWSER_ORIGIN_HEADER, browser_origin)
        .header(ORIGIN, browser_origin)
        .bearer_auth(token)
        .send()
        .map_err(|err| LoginError::Unavailable(format!("gateway login request failed: {err}")))?;
    if response.status().as_u16() == 401 {
        return Err(LoginError::Rejected);
    }
    if !response.status().is_success() {
        return Err(LoginError::Unavailable(format!(
            "gateway rejected login ({})",
            response.status()
        )));
    }
    let header = response
        .headers()
        .get(SET_COOKIE)
        .ok_or_else(|| {
            LoginError::Unavailable("gateway login returned no session cookie".to_string())
        })?
        .to_str()
        .map_err(|_| {
            LoginError::Unavailable("gateway login returned a non-text cookie".to_string())
        })?;
    cookie_for_gateway(header, gateway)
}

/// Attach the response cookie to the gateway's exact host before handing it to
/// the native webview store. WebKit and WebView2 distinguish an exact domain
/// (`gateway.example`) from a subdomain-matching one (`.gateway.example`); the
/// URL host can never carry that leading dot. Cookie domains contain no port.
fn cookie_for_gateway(header: &str, gateway: &Url) -> Result<Cookie<'static>, LoginError> {
    let host = gateway
        .host_str()
        .ok_or_else(|| LoginError::Unavailable("gateway URL has no host".to_string()))?;
    let parsed = cookie::Cookie::parse(header.to_string()).map_err(|err| {
        LoginError::Unavailable(format!("gateway returned an invalid cookie: {err}"))
    })?;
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

/// Home directory without pulling in a crate for it: `$HOME`.
#[cfg(desktop)]
fn dirs_home() -> Option<PathBuf> {
    let raw = env::var("HOME").ok();
    raw.filter(|value| !value.trim().is_empty())
        .map(PathBuf::from)
}

/// The local host home: `MEIVA_NODE_HOME` when set, else `$HOME/.meiva/host`.
///
/// Mirrors `base/paths/host_home.py`; `ui/app/src-tauri/src/autologin.rs` tests
/// consume the shared `base/host/tests/fixtures/host_home_cases.json` fixture.
#[cfg(desktop)]
fn resolve_host_home(node_home: Option<&str>, user_home: Option<&Path>) -> Result<PathBuf, String> {
    let default_home = || {
        user_home
            .ok_or_else(|| "cannot resolve the host home: HOME is not set".to_string())
            .map(|home| home.join(".meiva").join("host"))
    };
    let Some(raw) = node_home.filter(|value| !value.trim().is_empty()) else {
        return default_home();
    };
    if raw == "~" || raw.starts_with("~/") {
        let user_home =
            user_home.ok_or_else(|| "cannot resolve the host home: HOME is not set".to_string())?;
        let rest = raw.strip_prefix('~').unwrap_or("");
        let rest = rest.trim_start_matches('/');
        return Ok(user_home.join(rest));
    }
    if raw.starts_with('~') {
        return Err(format!(
            "MEIVA_NODE_HOME names another user's home: {raw:?}; give an absolute path, or one starting with ~/ or ~"
        ));
    }
    let home = PathBuf::from(raw);
    if !home.is_absolute() {
        return Err(format!(
            "MEIVA_NODE_HOME must be an absolute path, got {raw:?}"
        ));
    }
    Ok(home)
}

#[cfg(desktop)]
fn host_home() -> Result<PathBuf, String> {
    let configured = env::var("MEIVA_NODE_HOME").ok();
    let user_home = dirs_home();
    resolve_host_home(configured.as_deref(), user_home.as_deref())
}

/// The local token file named by `<host_home>/host.json`, or `None` when this
/// machine has no local host config.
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
    let object = document
        .as_object()
        .ok_or_else(|| format!("{} is not a JSON object", config_path.display()))?;
    match object.get("local_token_file") {
        None => Ok(Some(host_home.join(LOCAL_TOKEN_FILE_NAME))),
        Some(serde_json::Value::String(raw)) => {
            let path = PathBuf::from(raw);
            if !path.is_absolute() {
                return Err(format!(
                    "{} local_token_file must be an absolute path",
                    config_path.display()
                ));
            }
            Ok(Some(path))
        }
        Some(_) => Err(format!(
            "{} local_token_file must be an absolute path string",
            config_path.display()
        )),
    }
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

/// Read the desktop access token from the local token file named by
/// `host.json` `local_token_file` in the local host home.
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
    #[cfg(desktop)]
    use std::os::unix::fs::PermissionsExt;
    #[cfg(desktop)]
    use std::path::{Path, PathBuf};
    use std::time::Duration;

    use super::{browser_origin, cookie_for_gateway, endpoint, login_cookie, LoginError};
    #[cfg(desktop)]
    use super::{
        current_uid, local_token_in, read_local_token_file, resolve_host_home,
        token_file_from_host_json,
    };
    use tauri::webview::cookie::SameSite;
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
    fn the_host_home_matches_the_shared_cases() {
        let raw = include_str!("../../../../base/host/tests/fixtures/host_home_cases.json");
        let document: serde_json::Value =
            serde_json::from_str(raw).expect("parse host_home_cases.json");
        let cases = document["cases"].as_array().expect("cases array");
        for case in cases {
            let name = case["name"].as_str().expect("case name");
            let user_home = PathBuf::from(case["user_home"].as_str().expect("user_home"));
            let environ = case["environ"].as_object().expect("environ object");
            let node_home = environ
                .get("MEIVA_NODE_HOME")
                .and_then(serde_json::Value::as_str);
            let result = resolve_host_home(node_home, Some(&user_home));
            if case.get("error").and_then(serde_json::Value::as_bool) == Some(true) {
                assert!(result.is_err(), "{name}: expected an error, got {result:?}");
            } else {
                let expected = PathBuf::from(case["expected"].as_str().expect("expected path"));
                assert_eq!(result, Ok(expected), "{name}");
            }
        }
        assert!(resolve_host_home(None, None).is_err());
        assert!(resolve_host_home(Some("~/hosts/alpha"), None).is_err());
    }

    #[cfg(desktop)]
    #[test]
    fn reads_the_default_local_token_file_when_host_json_names_none() {
        let host = TempHost::new("default-token");
        host.write_host_json("{}");
        host.write_file("host-local.token", format!("{TOKEN}\n").as_bytes(), 0o600);
        assert_eq!(local_token_in(host.path()).unwrap().as_deref(), Some(TOKEN));
    }

    #[cfg(desktop)]
    #[test]
    fn reads_the_local_token_file_named_by_host_json() {
        let host = TempHost::new("named-token");
        let token_path = host.path().join("secrets").join("token");
        host.write_host_json(&format!(
            r#"{{"local_token_file":{}}}"#,
            serde_json::json!(token_path.to_string_lossy())
        ));
        host.write_file("secrets/token", TOKEN.as_bytes(), 0o600);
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
    fn malformed_host_json_and_invalid_token_paths_are_refused() {
        for text in [
            "not json",
            "[]",
            r#"{"local_token_file":7}"#,
            r#"{"local_token_file":null}"#,
            r#"{"local_token_file":"relative/token"}"#,
        ] {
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
    fn a_token_file_outside_the_host_home_is_refused() {
        let host = TempHost::new("outside-home");
        let outside = TempHost::new("outside-token");
        let path = outside.write_file("token", TOKEN.as_bytes(), 0o600);
        host.write_host_json(&format!(
            r#"{{"local_token_file":{}}}"#,
            serde_json::json!(path.to_string_lossy())
        ));
        let err = local_token_in(host.path()).unwrap_err();
        assert!(err.contains("inside the host home"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn a_symlinked_token_file_is_refused() {
        let host = TempHost::new("symlink-token");
        host.write_host_json("{}");
        let target = host.write_file("target", TOKEN.as_bytes(), 0o600);
        std::os::unix::fs::symlink(&target, host.path().join("host-local.token"))
            .expect("create symlink");
        let err = local_token_in(host.path()).unwrap_err();
        assert!(err.contains("symlink"), "{err}");
        assert!(!err.contains(TOKEN), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn a_token_file_must_be_private_and_owned_by_the_host_user() {
        let host = TempHost::new("token-permissions");
        let path = host.write_file("host-local.token", TOKEN.as_bytes(), 0o644);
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
            let path = host.write_file("host-local.token", raw, 0o600);
            let err = read_local_token_file(host.path(), &path, current_uid()).unwrap_err();
            assert!(err.contains("32 to 256 URL-safe"), "{err}");
        }
        let path = host.write_file("host-local.token", b"\xff\xfe", 0o600);
        let err = read_local_token_file(host.path(), &path, current_uid()).unwrap_err();
        assert!(err.contains("not ASCII text"), "{err}");
        let oversized: Vec<u8> = std::iter::repeat_n(b'a', 1025).collect();
        let path = host.write_file("host-local.token", &oversized, 0o600);
        let err = read_local_token_file(host.path(), &path, current_uid()).unwrap_err();
        assert!(err.contains("too large"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn host_json_token_path_must_be_absolute() {
        let host = TempHost::new("absolute-token-path");
        let path = token_file_from_host_json(host.path());
        assert_eq!(path.unwrap(), None);
        host.write_host_json(r#"{"local_token_file":"host-local.token"}"#);
        let err = token_file_from_host_json(host.path()).unwrap_err();
        assert!(err.contains("absolute path"), "{err}");
    }

    fn header_value<'a>(request: &'a str, name: &str) -> Option<&'a str> {
        request.lines().skip(1).find_map(|line| {
            let (key, value) = line.split_once(':')?;
            key.trim().eq_ignore_ascii_case(name).then(|| value.trim())
        })
    }

    fn start_server(
        status_line: &'static str,
        headers: &'static str,
    ) -> (Url, std::thread::JoinHandle<String>) {
        use std::io::{Read, Write};

        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind test server");
        let address = listener.local_addr().expect("test server address");
        let handle = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().expect("accept login request");
            stream
                .set_read_timeout(Some(Duration::from_secs(5)))
                .expect("set read timeout");
            let mut raw = Vec::new();
            let mut buf = [0u8; 1024];
            loop {
                let read = stream.read(&mut buf).expect("read login request");
                if read == 0 {
                    break;
                }
                raw.extend_from_slice(&buf[..read]);
                if raw.windows(4).any(|window| window == b"\r\n\r\n") {
                    break;
                }
            }
            let request = String::from_utf8(raw).expect("request is UTF-8");
            let response =
                format!("{status_line}\r\n{headers}Content-Length: 0\r\nConnection: close\r\n\r\n");
            stream
                .write_all(response.as_bytes())
                .expect("write login response");
            stream.flush().expect("flush login response");
            request
        });
        let url = Url::parse(&format!("http://{address}/")).expect("test gateway URL");
        (url, handle)
    }

    #[test]
    fn login_posts_the_token_as_bearer_with_the_browser_origin() {
        let (gateway, server) = start_server(
            "HTTP/1.1 200 OK",
            "Set-Cookie: meiva-node-session-test=session-token; Path=/api; HttpOnly; SameSite=Strict\r\n",
        );
        let origin = browser_origin(&gateway).unwrap();
        let cookie = login_cookie(&gateway, &origin, TOKEN).unwrap();
        let request = server.join().unwrap();
        assert!(
            request.starts_with("POST /api/auth/login HTTP/1.1\r\n"),
            "{request}"
        );
        assert_eq!(
            header_value(&request, "authorization"),
            Some(format!("Bearer {TOKEN}").as_str())
        );
        assert_eq!(
            header_value(&request, "x-meiva-browser-origin"),
            Some(origin.as_str())
        );
        assert_eq!(header_value(&request, "origin"), Some(origin.as_str()));
        assert_eq!(cookie.name(), "meiva-node-session-test");
        assert_eq!(cookie.value(), "session-token");
        assert_eq!(cookie.domain(), gateway.host_str());
    }

    #[test]
    fn a_rejected_token_is_rejected_and_not_retried() {
        let (gateway, server) = start_server("HTTP/1.1 401 Unauthorized", "");
        let origin = browser_origin(&gateway).unwrap();
        let err = login_cookie(&gateway, &origin, TOKEN).unwrap_err();
        assert!(matches!(err, LoginError::Rejected));
        let _ = server.join().unwrap();
    }

    #[test]
    fn a_refused_origin_or_missing_cookie_is_unavailable() {
        let (gateway, server) = start_server("HTTP/1.1 403 Forbidden", "");
        let origin = browser_origin(&gateway).unwrap();
        let err = login_cookie(&gateway, &origin, TOKEN).unwrap_err();
        assert!(matches!(err, LoginError::Unavailable(_)));
        let _ = server.join().unwrap();

        let (gateway, server) = start_server("HTTP/1.1 200 OK", "");
        let origin = browser_origin(&gateway).unwrap();
        let err = login_cookie(&gateway, &origin, TOKEN).unwrap_err();
        assert!(matches!(err, LoginError::Unavailable(_)));
        let _ = server.join().unwrap();
    }

    #[test]
    fn the_login_endpoint_hangs_off_the_gateway_origin() {
        let gateway = Url::parse("https://meiva.example.com:8280/").unwrap();
        assert_eq!(
            endpoint(&gateway, "/api/auth/login").unwrap().as_str(),
            "https://meiva.example.com:8280/api/auth/login"
        );
        assert_eq!(
            browser_origin(&gateway).unwrap(),
            "https://meiva.example.com:8280"
        );
    }

    #[test]
    fn gateway_cookie_keeps_security_flags_and_gets_the_gateway_domain() {
        let gateway = Url::parse("https://meiva.example.com:8280/").unwrap();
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
