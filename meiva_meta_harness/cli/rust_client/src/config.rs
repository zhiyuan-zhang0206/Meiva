//! Host home resolution, strict `meiva.token` reading, and `host.json` parsing.
//! Mirrors `base/paths/host_home.py`, `base/host/net/auth.py`,
//! `meiva_meta_harness/host/host_bootstrap.py`, and
//! `meiva_meta_harness/cli/commands/agents/node_client.py`.

use serde_json::Value;
use std::collections::BTreeMap;
use std::ffi::CString;
use std::fs::{self, File};
use std::io::Read;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::io::{AsRawFd, FromRawFd};
use std::path::{Path, PathBuf};

pub const HOST_HOME_ENV: &str = "MEIVA_NODE_HOME";
pub const HOST_CONFIG_FILE_NAME: &str = "host.json";
pub const MEIVA_TOKEN_FILE_NAME: &str = "meiva.token";
pub const DEFAULT_ROOT_PORT: u16 = 18283;
const MAX_TOKEN_BYTES: usize = 1024;

#[derive(Debug, Clone)]
pub struct HostConfig {
    pub node: String,
    pub browser_port: Option<u16>,
    pub root_port: u16,
    pub peer_endpoints: BTreeMap<String, String>,
    pub config_path: PathBuf,
}

fn expand_home(raw: &str, user_home: &Path) -> Result<PathBuf, String> {
    if raw == "~" {
        return Ok(user_home.to_path_buf());
    }
    if let Some(rest) = raw.strip_prefix("~/") {
        return Ok(user_home.join(rest));
    }
    if raw.starts_with('~') {
        return Err(format!(
            "{HOST_HOME_ENV} must not use ~user syntax: {raw:?}"
        ));
    }
    Ok(PathBuf::from(raw))
}

pub fn resolve_host_home(env: &BTreeMap<String, String>) -> Result<PathBuf, String> {
    let user_home = env
        .get("HOME")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .ok_or_else(|| "HOME is unset".to_string())?;
    let Some(raw) = env.get(HOST_HOME_ENV).filter(|s| !s.trim().is_empty()) else {
        return Ok(user_home.join(".meiva").join("host"));
    };
    let expanded = expand_home(raw, &user_home)?;
    if !expanded.is_absolute() {
        return Err(format!(
            "{HOST_HOME_ENV} must be an absolute path, got {raw:?}"
        ));
    }
    Ok(expanded)
}

fn is_valid_token_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'~' | b'-')
}

/// Open `<host_home>/meiva.token` strictly without following symlinks and require mode `0600`.
pub fn read_token_file(path: &Path) -> Result<String, String> {
    if !path.is_absolute() {
        return Err(format!(
            "meiva.token path must be absolute: {}",
            path.display()
        ));
    }
    let c_path = CString::new(path.as_os_str().as_bytes())
        .map_err(|_| format!("invalid path: {}", path.display()))?;
    let flags = libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK;
    let fd = unsafe { libc::open(c_path.as_ptr(), flags) };
    if fd < 0 {
        return Err(format!(
            "meiva.token cannot be opened safely at {}: {}",
            path.display(),
            std::io::Error::last_os_error()
        ));
    }
    // Safety: `fd` was just returned by `open` and is owned exclusively by `file`.
    let mut file = unsafe { File::from_raw_fd(fd) };
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    if unsafe { libc::fstat(file.as_raw_fd(), &mut st) } != 0 {
        return Err(format!(
            "meiva.token fstat failed at {}: {}",
            path.display(),
            std::io::Error::last_os_error()
        ));
    }
    let mode = st.st_mode;
    if (mode & libc::S_IFMT) != libc::S_IFREG || (mode & 0o077) != 0 {
        return Err(format!(
            "meiva.token file must be a regular file with mode 0600: {}",
            path.display()
        ));
    }
    let mut buf = Vec::with_capacity(128);
    file.by_ref()
        .take((MAX_TOKEN_BYTES + 1) as u64)
        .read_to_end(&mut buf)
        .map_err(|e| format!("meiva.token cannot be read at {}: {e}", path.display()))?;
    if buf.len() > MAX_TOKEN_BYTES {
        return Err(format!("meiva.token file is too large: {}", path.display()));
    }
    let text = std::str::from_utf8(&buf)
        .map_err(|_| format!("meiva.token must be ASCII text: {}", path.display()))?;
    if !text.is_ascii() {
        return Err(format!(
            "meiva.token must be ASCII text: {}",
            path.display()
        ));
    }
    let token = text.trim();
    if !(32..=256).contains(&token.len()) || !token.bytes().all(is_valid_token_char) {
        return Err("meiva.token must be 32 to 256 URL-safe characters".to_string());
    }
    Ok(token.to_string())
}

fn parse_port(value: &Value, field: &str) -> Result<u16, String> {
    let Some(num) = value.as_u64() else {
        return Err(format!("{field} must be an integer port (1..=65535)"));
    };
    if num == 0 || num > u16::MAX as u64 {
        return Err(format!("{field} out of range: {num}"));
    }
    Ok(num as u16)
}

pub fn load_host_config(host_home: &Path) -> Result<HostConfig, String> {
    let config_path = host_home.join(HOST_CONFIG_FILE_NAME);
    if !config_path.exists() {
        return Err(format!(
            "host home {} has no host.json, which names its Host's port",
            host_home.display()
        ));
    }
    let raw = fs::read(&config_path)
        .map_err(|e| format!("failed to read {}: {e}", config_path.display()))?;
    let parsed: Value = serde_json::from_slice(&raw)
        .map_err(|e| format!("{} is not valid JSON: {e}", config_path.display()))?;
    let Some(obj) = parsed.as_object() else {
        return Err(format!("{} must be a JSON object", config_path.display()));
    };
    let node = obj
        .get("node")
        .and_then(Value::as_str)
        .unwrap_or("unknown")
        .to_string();
    let mut browser_port = None;
    let mut root_port = DEFAULT_ROOT_PORT;
    if let Some(deploy) = obj.get("deploy").and_then(Value::as_object) {
        if let Some(bp) = deploy.get("browser_port") {
            browser_port = Some(parse_port(bp, "deploy.browser_port")?);
        }
        if let Some(rp) = deploy.get("root_port") {
            root_port = parse_port(rp, "deploy.root_port")?;
        }
    }
    let mut peer_endpoints = BTreeMap::new();
    if let Some(endpoints) = obj
        .get("peer")
        .and_then(Value::as_object)
        .and_then(|p| p.get("endpoints"))
        .and_then(Value::as_object)
    {
        for (name, val) in endpoints {
            if let Some(url) = val.as_str() {
                peer_endpoints.insert(name.clone(), url.to_string());
            }
        }
    }
    Ok(HostConfig {
        node,
        browser_port,
        root_port,
        peer_endpoints,
        config_path,
    })
}

pub fn require_browser_port(cfg: &HostConfig) -> Result<u16, String> {
    cfg.browser_port.ok_or_else(|| {
        format!(
            "{} has no `deploy.browser_port`, which names its Host's port",
            cfg.config_path.display()
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("meiva-cli-cfg-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn enforces_host_home_resolution() {
        let mut env = BTreeMap::new();
        env.insert("HOME".to_string(), "/Users/alice".to_string());
        assert_eq!(
            resolve_host_home(&env).unwrap(),
            PathBuf::from("/Users/alice/.meiva/host")
        );
        env.insert(HOST_HOME_ENV.to_string(), "~/custom-host".to_string());
        assert_eq!(
            resolve_host_home(&env).unwrap(),
            PathBuf::from("/Users/alice/custom-host")
        );
        env.insert(HOST_HOME_ENV.to_string(), "relative/host".to_string());
        assert!(resolve_host_home(&env).is_err());
    }

    #[test]
    fn enforces_strict_token_permissions_and_rejects_symlinks() {
        let dir = temp_dir("token");
        let tok = dir.join("meiva.token");
        let valid = "a".repeat(40);
        fs::write(&tok, &valid).unwrap();
        fs::set_permissions(&tok, fs::Permissions::from_mode(0o644)).unwrap();
        assert!(read_token_file(&tok).is_err());
        fs::set_permissions(&tok, fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(read_token_file(&tok).unwrap(), valid);

        let sym = dir.join("sym.token");
        std::os::unix::fs::symlink(&tok, &sym).unwrap();
        assert!(read_token_file(&sym).is_err());
        let _ = fs::remove_dir_all(&dir);
    }
}
