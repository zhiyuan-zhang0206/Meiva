//! Native login — exchange a cluster secret for a short-lived session cookie
//! without exposing the long-lived secret to remote web code.
//!
//! Desktop reads its local cluster secret from the host credentials file named by
//! `host.json` `credentials_file`; Android passes a secret held by its Keystore
//! plugin. In both cases Rust presents the secret
//! to the gateway only as the bearer of a one-time login-ticket request (the
//! secret is a bearer, not the web login password), redeems the ticket for the
//! session cookie, installs only that HTTP-only cookie in the webview store, and
//! loads the console after a successful exchange.

#[cfg(desktop)]
use std::collections::HashSet;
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
use reqwest::header::SET_COOKIE;
use reqwest::redirect::Policy;
use serde::Deserialize;
use tauri::webview::{cookie, Cookie};
#[cfg(target_os = "android")]
use tauri::AppHandle;
use tauri::{Url, WebviewWindow};

use crate::urls::Endpoints;

/// Credential name the desktop app reads from the host credentials file.
#[cfg(desktop)]
const SECRET_KEY: &str = "MEIVA_CLUSTER_SECRET";

/// Size limit shared with `base/host/credentials.py`.
#[cfg(desktop)]
const MAX_CREDENTIAL_FILE_BYTES: u64 = 64 * 1024;

/// Keep a stalled gateway from pinning the native login helper indefinitely.
const LOGIN_TIMEOUT: Duration = Duration::from_secs(10);

/// A login failure that is safe to report without exposing the secret.
#[derive(Debug)]
pub enum LoginError {
    /// The gateway received the secret as a bearer and explicitly rejected it.
    Rejected,
    /// Transport, protocol, or cookie-installation failure.
    Unavailable(String),
}

#[cfg(target_os = "android")]
impl LoginError {
    /// User-safe command error text; no variant carries the submitted secret.
    pub fn message(&self) -> String {
        match self {
            Self::Rejected => "AUTH_FAILED: the gateway rejected the cluster secret".to_string(),
            Self::Unavailable(message) => message.clone(),
        }
    }
}

/// Start one native login attempt and reload the console if it succeeds.
///
/// Startup callers intentionally do not retry failures: a rejected stored
/// secret must fall back to the regular console login instead of risking the
/// gateway's brute-force protections.
#[cfg(desktop)]
pub fn start(window: WebviewWindow, endpoints: Endpoints, secret: String) {
    std::thread::spawn(move || match login(&window, &endpoints, &secret) {
        Ok(()) => {
            if let Err(err) = window.navigate(endpoints.entry) {
                log::error!("could not reload the console after auto-login: {err}");
            }
        }
        Err(LoginError::Rejected) => {
            log::warn!("stored auto-login secret was rejected; showing the console login");
        }
        Err(LoginError::Unavailable(err)) => log::warn!("native auto-login unavailable: {err}"),
    });
}

/// Exchange `secret` for a session cookie and install it into `window`.
///
/// This intentionally leaves navigation to the caller: onboarding needs to
/// persist a Keystore secret only after the cookie exchange has succeeded,
/// while startup reloads the already-created console window afterwards.
#[cfg(desktop)]
pub fn login(
    window: &WebviewWindow,
    endpoints: &Endpoints,
    secret: &str,
) -> Result<(), LoginError> {
    let cookie = login_cookie(&endpoints.gateway, secret)?;
    window
        .set_cookie(cookie)
        .map_err(|err| LoginError::Unavailable(format!("could not install session cookie: {err}")))
}

/// Start one Android native login attempt through the platform cookie store.
#[cfg(target_os = "android")]
pub fn start(app: AppHandle, window: WebviewWindow, endpoints: Endpoints, secret: String) {
    tauri::async_runtime::spawn(async move {
        match login(&app, &endpoints, &secret).await {
            Ok(()) => {
                if let Err(err) = window.navigate(endpoints.entry) {
                    log::error!("could not reload the console after auto-login: {err}");
                }
            }
            Err(LoginError::Rejected) => {
                log::warn!("stored auto-login secret was rejected; showing the console login");
            }
            Err(LoginError::Unavailable(err)) => {
                log::warn!("native auto-login unavailable: {err}");
            }
        }
    });
}

/// Exchange `secret` for a session cookie and install it through Android's
/// `CookieManager`, which is the WebView store the console actually reads.
#[cfg(target_os = "android")]
pub async fn login(app: &AppHandle, endpoints: &Endpoints, secret: &str) -> Result<(), LoginError> {
    let gateway = endpoints.gateway.clone();
    let secret = secret.to_string();
    let cookie = tauri::async_runtime::spawn_blocking(move || login_cookie(&gateway, &secret))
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

/// The login-ticket answer. The gateway also reports the ticket's lifetime,
/// which this one-shot exchange has no use for.
#[derive(Deserialize)]
struct TicketResponse {
    ticket: String,
}

/// The gateway URL of `path`.
fn endpoint(gateway: &Url, path: &str) -> Result<Url, LoginError> {
    gateway
        .join(path)
        .map_err(|err| LoginError::Unavailable(format!("invalid gateway login URL: {err}")))
}

/// Read the ticket out of the gateway's login-ticket answer.
fn ticket_from_body(body: &str) -> Result<String, LoginError> {
    serde_json::from_str::<TicketResponse>(body)
        .map(|answer| answer.ticket)
        .map_err(|err| {
            LoginError::Unavailable(format!("gateway login returned no login ticket: {err}"))
        })
}

/// Ask the gateway for a one-time login ticket, presenting the secret as the
/// bearer. Only this request carries the secret, and only as a header.
fn issue_ticket(client: &Client, gateway: &Url, secret: &str) -> Result<String, LoginError> {
    let url = endpoint(gateway, "/api/auth/login-ticket")?;
    let response = client
        .post(url.as_str())
        .bearer_auth(secret)
        .send()
        .map_err(|err| LoginError::Unavailable(format!("gateway login request failed: {err}")))?;
    if matches!(response.status().as_u16(), 401 | 403) {
        return Err(LoginError::Rejected);
    }
    if !response.status().is_success() {
        return Err(LoginError::Unavailable(format!(
            "gateway rejected login ({})",
            response.status()
        )));
    }
    let body = response.text().map_err(|err| {
        LoginError::Unavailable(format!("gateway login answer unreadable: {err}"))
    })?;
    ticket_from_body(&body)
}

/// Exchange the ticket for the session cookie. The ticket is the credential
/// here, so this request carries no bearer. The response body is intentionally
/// ignored; the status and cookie header are the complete contract.
fn redeem_ticket(
    client: &Client,
    gateway: &Url,
    ticket: &str,
) -> Result<Cookie<'static>, LoginError> {
    let url = endpoint(gateway, "/api/auth/login-ticket/redeem")?;
    let response = client
        .post(url.as_str())
        .json(&serde_json::json!({ "ticket": ticket }))
        .send()
        .map_err(|err| LoginError::Unavailable(format!("gateway login request failed: {err}")))?;
    if !response.status().is_success() {
        return Err(LoginError::Unavailable(format!(
            "gateway rejected the login ticket ({})",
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

/// Exchange the secret for a session cookie: a one-time login ticket asked for
/// with the secret as the bearer, then redeemed. This is the exchange `meiva
/// start`'s one-time browser link makes; the secret is not a login password.
fn login_cookie(gateway: &Url, secret: &str) -> Result<Cookie<'static>, LoginError> {
    let client = Client::builder()
        .timeout(LOGIN_TIMEOUT)
        // Never follow a redirect with the cluster secret in a request header.
        // The configured gateway endpoint itself must answer the login.
        .redirect(Policy::none())
        .build()
        .map_err(|err| LoginError::Unavailable(format!("could not build login client: {err}")))?;
    let ticket = issue_ticket(&client, gateway, secret)?;
    redeem_ticket(&client, gateway, &ticket)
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

/// The local host home: `$MEIVA_HOME` when set, else `~/.meiva/host`.
///
/// The deployed host sets `MEIVA_HOME` to its host home; a GUI launch without
/// the variable uses the default host layout.
#[cfg(desktop)]
fn resolve_host_home(
    meiva_home: Option<&str>,
    user_home: Option<&Path>,
) -> Result<PathBuf, String> {
    if let Some(raw) = meiva_home.filter(|value| !value.trim().is_empty()) {
        let home = PathBuf::from(raw);
        if !home.is_absolute() {
            return Err(format!("MEIVA_HOME must be an absolute path, got {raw:?}"));
        }
        return Ok(home);
    }
    let user_home =
        user_home.ok_or_else(|| "cannot resolve the host home: HOME is not set".to_string())?;
    Ok(user_home.join(".meiva").join("host"))
}

#[cfg(desktop)]
fn host_home() -> Result<PathBuf, String> {
    let configured = env::var("MEIVA_HOME").ok();
    let user_home = dirs_home();
    resolve_host_home(configured.as_deref(), user_home.as_deref())
}

/// `host.json`'s `credentials_file`: a path relative to the host home, with no
/// parent traversal, matching `base/host/credentials.py:relative_credentials_path`.
#[cfg(desktop)]
fn relative_credentials_path(raw: &str) -> Result<PathBuf, String> {
    let mut relative = PathBuf::new();
    for component in Path::new(raw).components() {
        match component {
            std::path::Component::Normal(part) => {
                if relative.as_os_str().is_empty() && part.to_str() == Some("~") {
                    return Err(
                        "host.json credentials_file must be a relative path within the host home"
                            .to_string(),
                    );
                }
                relative.push(part);
            }
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir
            | std::path::Component::RootDir
            | std::path::Component::Prefix(_) => {
                return Err(
                    "host.json credentials_file must be a relative path within the host home"
                        .to_string(),
                );
            }
        }
    }
    if relative.as_os_str().is_empty() {
        return Err(
            "host.json credentials_file must be a relative path within the host home".to_string(),
        );
    }
    Ok(relative)
}

/// The credentials file named by `<host_home>/host.json`, or `None` when this
/// machine has no local host config or its config names no credentials file.
#[cfg(desktop)]
fn credentials_file_from_host_json(host_home: &Path) -> Result<Option<PathBuf>, String> {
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
    match object.get("credentials_file") {
        None | Some(serde_json::Value::Null) => Ok(None),
        Some(serde_json::Value::String(raw)) => {
            Ok(Some(host_home.join(relative_credentials_path(raw)?)))
        }
        Some(_) => Err(format!(
            "{} credentials_file must be a relative path string",
            config_path.display()
        )),
    }
}

#[cfg(all(desktop, unix))]
fn current_uid() -> u32 {
    // SAFETY: geteuid takes no arguments and has no memory to manage.
    unsafe { libc::geteuid() }
}

/// Read a credentials file with the host's strict checks: regular file, not a
/// symlink, mode 0600, owned by `uid`, inside the host home, at most 64 KiB.
#[cfg(desktop)]
fn read_credentials_raw(host_home: &Path, path: &Path, uid: u32) -> Result<Vec<u8>, String> {
    #[cfg(not(unix))]
    {
        let _ = (host_home, path, uid);
        return Err(format!(
            "credentials file cannot be read on this platform: {}",
            path.display()
        ));
    }
    #[cfg(unix)]
    {
        use std::fs::OpenOptions;

        let info = match std::fs::symlink_metadata(path) {
            Ok(info) => info,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                return Err(format!(
                    "credentials file named by host.json does not exist: {}",
                    path.display()
                ));
            }
            Err(err) => {
                return Err(format!(
                    "cannot inspect credentials file {}: {err}",
                    path.display()
                ));
            }
        };
        if info.file_type().is_symlink() {
            return Err(format!(
                "credentials file must not be a symlink: {}",
                path.display()
            ));
        }
        if !info.file_type().is_file() {
            return Err(format!(
                "credentials file must be a regular file: {}",
                path.display()
            ));
        }
        let resolved = std::fs::canonicalize(path)
            .map_err(|_| format!("credentials file cannot be resolved: {}", path.display()))?;
        let resolved_home = std::fs::canonicalize(host_home).map_err(|err| {
            format!(
                "cannot resolve the host home {}: {err}",
                host_home.display()
            )
        })?;
        if !resolved.starts_with(&resolved_home) {
            return Err(format!(
                "credentials file must stay inside the host home: {}",
                path.display()
            ));
        }
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)
            .map_err(|err| format!("cannot open credentials file {}: {err}", path.display()))?;
        let opened = file
            .metadata()
            .map_err(|err| format!("cannot inspect credentials file {}: {err}", path.display()))?;
        if !opened.file_type().is_file() {
            return Err(format!(
                "credentials file must be a regular file: {}",
                path.display()
            ));
        }
        if opened.mode() & 0o777 != 0o600 {
            return Err(format!(
                "credentials file must have mode 0600: {}",
                path.display()
            ));
        }
        if opened.uid() != uid {
            return Err(format!(
                "credentials file must be owned by the host user: {}",
                path.display()
            ));
        }
        let mut raw = Vec::new();
        let mut limited = file.take(MAX_CREDENTIAL_FILE_BYTES + 1);
        limited
            .read_to_end(&mut raw)
            .map_err(|err| format!("cannot read credentials file {}: {err}", path.display()))?;
        if raw.len() as u64 > MAX_CREDENTIAL_FILE_BYTES {
            return Err(format!("credentials file is too large: {}", path.display()));
        }
        Ok(raw)
    }
}

/// Parse a host credentials file by the rules owned by
/// `base/host/credentials.py`; return only the desktop cluster secret.
///
/// Errors name the path, line and kind only; no malformed line and no value
/// ever appears in an error.
#[cfg(desktop)]
fn parse_credentials(path: &Path, raw: &[u8]) -> Result<Option<String>, String> {
    if raw.starts_with(&[0xEF, 0xBB, 0xBF]) {
        return Err(format!(
            "{}:1: UTF-8 byte-order mark (BOM) is not supported; write the file as UTF-8 without a BOM",
            path.display()
        ));
    }
    let text = std::str::from_utf8(raw)
        .map_err(|_| format!("credentials file is not UTF-8 text: {}", path.display()))?;
    let mut seen: HashSet<&str> = HashSet::new();
    let mut secret = None;
    for (index, raw_line) in text.lines().enumerate() {
        let line_number = index + 1;
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((raw_name, raw_value)) = line.split_once('=') else {
            return Err(format!(
                "{}:{line_number}: expected NAME=value",
                path.display()
            ));
        };
        let name = raw_name.trim();
        let value = raw_value.trim();
        if !valid_credential_name(name) {
            return Err(format!(
                "{}:{line_number}: unknown credential name",
                path.display()
            ));
        }
        if !seen.insert(name) {
            return Err(format!(
                "{}:{line_number}: duplicate credential {name}",
                path.display()
            ));
        }
        let quoted = value.len() >= 2
            && matches!(
                (value.as_bytes().first(), value.as_bytes().last()),
                (Some(b'\''), Some(b'\'')) | (Some(b'"'), Some(b'"'))
            );
        if quoted || value.contains(" #") {
            return Err(format!(
                "{}:{line_number}: credential {name}: quotes/inline comments are not supported; write the raw value",
                path.display()
            ));
        }
        if value.is_empty() {
            return Err(format!(
                "{}:{line_number}: credential {name} has an empty value",
                path.display()
            ));
        }
        if value.contains('\0') || value.contains('\r') {
            return Err(format!(
                "{}:{line_number}: credential {name} carries a control character",
                path.display()
            ));
        }
        if name == SECRET_KEY {
            secret = Some(value.to_string());
        }
    }
    Ok(secret)
}

#[cfg(desktop)]
fn valid_credential_name(name: &str) -> bool {
    let mut bytes = name.bytes();
    matches!(bytes.next(), Some(byte) if byte.is_ascii_uppercase())
        && bytes.all(|byte| byte.is_ascii_uppercase() || byte.is_ascii_digit() || byte == b'_')
}

#[cfg(desktop)]
fn host_credentials_secret(host_home: &Path) -> Result<Option<String>, String> {
    let Some(path) = credentials_file_from_host_json(host_home)? else {
        return Ok(None);
    };
    #[cfg(unix)]
    let raw = read_credentials_raw(host_home, &path, current_uid())?;
    #[cfg(not(unix))]
    let raw = read_credentials_raw(host_home, &path, 0)?;
    parse_credentials(&path, &raw)
}

/// Read the desktop cluster secret from the host credentials file named by
/// `host.json` `credentials_file` in the local host home.
///
/// `None` means this machine has no local host secret: no host home, no
/// `host.json`, no named credentials file, or no `MEIVA_CLUSTER_SECRET` line.
/// A named file that is missing, unreadable or malformed is refused with an
/// error log. The value is never logged.
#[cfg(desktop)]
pub fn cluster_secret() -> Option<String> {
    match host_home().and_then(|home| host_credentials_secret(&home)) {
        Ok(secret) => secret,
        Err(err) => {
            log::error!("desktop auto-login secret refused: {err}");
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

    use super::{cookie_for_gateway, endpoint, ticket_from_body, LoginError};
    #[cfg(desktop)]
    use super::{
        current_uid, host_credentials_secret, parse_credentials, read_credentials_raw,
        relative_credentials_path, resolve_host_home,
    };
    use tauri::webview::cookie::SameSite;
    use tauri::Url;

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

        fn write_credentials(&self, relative: &str, raw: &[u8]) -> PathBuf {
            let path = self.root.join(relative);
            if let Some(parent) = path.parent() {
                std::fs::create_dir_all(parent).expect("create credentials parent");
            }
            std::fs::write(&path, raw).expect("write credentials");
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
                .expect("set credentials mode");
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
    fn the_host_home_is_meiva_home_or_the_default_host_layout() {
        let user_home = Path::new("/Users/operator");
        assert_eq!(
            resolve_host_home(None, Some(user_home)).unwrap(),
            user_home.join(".meiva").join("host")
        );
        assert_eq!(
            resolve_host_home(Some("  "), Some(user_home)).unwrap(),
            user_home.join(".meiva").join("host")
        );
        assert_eq!(
            resolve_host_home(Some("/scratch/host"), Some(user_home)).unwrap(),
            PathBuf::from("/scratch/host")
        );
        assert!(resolve_host_home(Some("relative/host"), Some(user_home)).is_err());
        assert!(resolve_host_home(None, None).is_err());
    }

    #[cfg(desktop)]
    #[test]
    fn credentials_file_path_stays_relative_and_inside_the_host_home() {
        assert_eq!(
            relative_credentials_path("secrets/credentials").unwrap(),
            PathBuf::from("secrets").join("credentials")
        );
        assert_eq!(
            relative_credentials_path("./credentials").unwrap(),
            PathBuf::from("credentials")
        );
        for bad in [
            "",
            ".",
            "../credentials",
            "/etc/credentials",
            "~/credentials",
        ] {
            assert!(relative_credentials_path(bad).is_err(), "{bad}");
        }
    }

    #[cfg(desktop)]
    #[test]
    fn reads_the_secret_from_the_named_host_credentials_file() {
        let host = TempHost::new("reads-secret");
        host.write_host_json(r#"{"credentials_file":"secrets/credentials"}"#);
        host.write_credentials(
            "secrets/credentials",
            b"# comment\n\nOPENAI_API_KEY=other\nMEIVA_CLUSTER_SECRET=s3cret\n",
        );
        assert_eq!(
            host_credentials_secret(host.path()).unwrap().as_deref(),
            Some("s3cret")
        );
    }

    #[cfg(desktop)]
    #[test]
    fn host_config_without_a_credentials_file_has_no_local_secret() {
        let host = TempHost::new("no-credentials");
        assert_eq!(host_credentials_secret(host.path()).unwrap(), None);
        host.write_host_json("{}");
        assert_eq!(host_credentials_secret(host.path()).unwrap(), None);
        host.write_host_json(r#"{"credentials_file":null}"#);
        assert_eq!(host_credentials_secret(host.path()).unwrap(), None);
    }

    #[cfg(desktop)]
    #[test]
    fn a_named_missing_credentials_file_is_refused() {
        let host = TempHost::new("missing-file");
        host.write_host_json(r#"{"credentials_file":"credentials"}"#);
        let err = host_credentials_secret(host.path()).unwrap_err();
        assert!(err.contains("does not exist"), "{err}");
        assert!(!err.contains("s3cret"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn a_non_string_credentials_file_is_refused() {
        let host = TempHost::new("bad-credentials-field");
        host.write_host_json(r#"{"credentials_file":7}"#);
        let err = host_credentials_secret(host.path()).unwrap_err();
        assert!(err.contains("relative path string"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn strict_credentials_syntax_accepts_comments_padding_and_crlf() {
        let text =
            "  # comment\r\n\r\nOPENAI_API_KEY=other\r\n  MEIVA_CLUSTER_SECRET = s3cret  \r\n";
        assert_eq!(
            parse_credentials(Path::new("credentials"), text.as_bytes())
                .unwrap()
                .as_deref(),
            Some("s3cret")
        );
    }

    #[cfg(desktop)]
    #[test]
    fn malformed_credentials_are_refused_without_echoing_the_value() {
        let cases = [
            ("MEIVA_CLUSTER_SECRET\n", "expected NAME=value"),
            ("MEIVA_CLUSTER_SECRET=\n", "empty value"),
            (
                "export MEIVA_CLUSTER_SECRET=s3cret\n",
                "unknown credential name",
            ),
            (
                "MEIVA_CLUSTER_SECRET='s3cret'\n",
                "quotes/inline comments are not supported",
            ),
            (
                "MEIVA_CLUSTER_SECRET=\"s3cret\"\n",
                "quotes/inline comments are not supported",
            ),
            (
                "MEIVA_CLUSTER_SECRET=s3cret # note\n",
                "quotes/inline comments are not supported",
            ),
            (
                "MEIVA_CLUSTER_SECRET=first\nMEIVA_CLUSTER_SECRET=s3cret\n",
                "duplicate credential",
            ),
        ];
        for (text, fragment) in cases {
            let err = parse_credentials(Path::new("credentials"), text.as_bytes()).unwrap_err();
            assert!(err.contains(fragment), "{err}");
            assert!(!err.contains("s3cret"), "{err}");
            assert!(!err.contains("first"), "{err}");
        }
    }

    #[cfg(desktop)]
    #[test]
    fn a_bom_is_refused_explicitly() {
        let raw = b"\xef\xbb\xbfMEIVA_CLUSTER_SECRET=s3cret\n";
        let err = parse_credentials(Path::new("credentials"), raw).unwrap_err();
        assert!(err.contains(":1:"), "{err}");
        assert!(err.contains("byte-order mark (BOM)"), "{err}");
        assert!(!err.contains("s3cret"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn a_control_character_and_invalid_utf8_are_refused() {
        let control = parse_credentials(
            Path::new("credentials"),
            b"MEIVA_CLUSTER_SECRET=s3\x00cret\n",
        )
        .unwrap_err();
        assert!(control.contains("control character"), "{control}");
        assert!(!control.contains("s3"), "{control}");
        let utf8 = parse_credentials(Path::new("credentials"), b"\xff").unwrap_err();
        assert!(utf8.contains("not UTF-8 text"), "{utf8}");
    }

    #[cfg(desktop)]
    #[test]
    fn a_file_without_the_secret_yields_nothing() {
        let text = "OPENAI_API_KEY=other\nMEIVA_CLUSTER_SECRET_FILE=/tmp/x\n";
        assert_eq!(
            parse_credentials(Path::new("credentials"), text.as_bytes()).unwrap(),
            None
        );
    }

    #[cfg(desktop)]
    #[test]
    fn credentials_file_must_be_mode_0600() {
        let host = TempHost::new("wrong-mode");
        host.write_host_json(r#"{"credentials_file":"credentials"}"#);
        let path = host.write_credentials("credentials", b"MEIVA_CLUSTER_SECRET=s3cret\n");
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644))
            .expect("set credentials mode");
        let err = host_credentials_secret(host.path()).unwrap_err();
        assert!(err.contains("mode 0600"), "{err}");
        assert!(!err.contains("s3cret"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn credentials_file_must_not_be_a_symlink() {
        let host = TempHost::new("symlink");
        host.write_host_json(r#"{"credentials_file":"credentials"}"#);
        let target = host.write_credentials("target", b"MEIVA_CLUSTER_SECRET=s3cret\n");
        std::os::unix::fs::symlink(&target, host.path().join("credentials"))
            .expect("create symlink");
        let err = host_credentials_secret(host.path()).unwrap_err();
        assert!(err.contains("symlink"), "{err}");
        assert!(!err.contains("s3cret"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn credentials_file_must_belong_to_the_host_user() {
        let host = TempHost::new("wrong-owner");
        host.write_host_json(r#"{"credentials_file":"credentials"}"#);
        let path = host.write_credentials("credentials", b"MEIVA_CLUSTER_SECRET=s3cret\n");
        let err =
            read_credentials_raw(host.path(), &path, current_uid().wrapping_add(1)).unwrap_err();
        assert!(err.contains("owned by the host user"), "{err}");
        assert!(!err.contains("s3cret"), "{err}");
    }

    #[cfg(desktop)]
    #[test]
    fn an_oversized_credentials_file_is_refused() {
        let host = TempHost::new("oversized");
        host.write_host_json(r#"{"credentials_file":"credentials"}"#);
        let mut raw = b"MEIVA_CLUSTER_SECRET=".to_vec();
        raw.extend(std::iter::repeat_n(b'x', 64 * 1024));
        raw.push(b'\n');
        host.write_credentials("credentials", &raw);
        let err = host_credentials_secret(host.path()).unwrap_err();
        assert!(err.contains("too large"), "{err}");
    }

    #[test]
    fn the_ticket_is_read_from_the_gateway_answer() {
        let body = r#"{"ticket":"ticket.human-ab.cd","expires_in_seconds":120}"#;
        assert_eq!(ticket_from_body(body).unwrap(), "ticket.human-ab.cd");
    }

    #[test]
    fn an_answer_without_a_ticket_is_unavailable_not_rejected() {
        for body in [r#"{"ok":true}"#, "not json", r#"{"ticket":7}"#] {
            assert!(matches!(
                ticket_from_body(body),
                Err(LoginError::Unavailable(_))
            ));
        }
    }

    #[test]
    fn the_login_endpoints_hang_off_the_gateway_origin() {
        let gateway = Url::parse("https://meiva.example.com:8280/").unwrap();
        assert_eq!(
            endpoint(&gateway, "/api/auth/login-ticket")
                .unwrap()
                .as_str(),
            "https://meiva.example.com:8280/api/auth/login-ticket"
        );
        assert_eq!(
            endpoint(&gateway, "/api/auth/login-ticket/redeem")
                .unwrap()
                .as_str(),
            "https://meiva.example.com:8280/api/auth/login-ticket/redeem"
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
