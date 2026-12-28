//! Host home resolution, strict `meiva.token` reading, and `host.json` parsing.
//! Mirrors `base/paths/host_home.py`, `base/host/net/auth.py`,
//! `meiva_meta_harness/host/host_bootstrap.py`, and
//! `meiva_meta_harness/cli/commands/agents/node_client.py`.

use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::ffi::{CString, OsStr, OsString};
use std::fs::{self, File};
use std::io::{ErrorKind, Read};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::io::{AsRawFd, FromRawFd};
use std::path::{Path, PathBuf};

pub const HOST_HOME_ENV: &str = "MEIVA_NODE_HOME";
pub const HOST_CONFIG_FILE_NAME: &str = "host.json";
pub const MEIVA_TOKEN_FILE_NAME: &str = "meiva.token";
const DEFAULT_BROWSER_PORT: u16 = 8280;
const DEFAULT_ROOT_PORT: u16 = 18283;
const MAX_TOKEN_BYTES: usize = 1024;

/// The variables this binary reads, as the bytes the environment holds.
pub type Env = BTreeMap<String, OsString>;

/// The value of `key`, unless it is unset or blank.
pub fn env_value<'a>(env: &'a Env, key: &str) -> Option<&'a OsStr> {
    env.get(key)
        .map(OsString::as_os_str)
        .filter(|raw| !raw.to_string_lossy().trim().is_empty())
}

#[derive(Debug, Clone)]
pub struct HostConfig {
    pub node: String,
    /// `None` when `host.json` has no `deploy` section.
    pub browser_port: Option<u16>,
    /// Where `meiva-root` listens: `peer.host` when this machine has peers, else loopback.
    pub root_addr: SocketAddr,
    pub peer_endpoints: BTreeMap<String, String>,
    pub config_path: PathBuf,
}

/// `MEIVA_NODE_HOME`, else `~/.meiva/host`. An absolute path needs no `HOME`.
pub fn resolve_host_home(env: &Env) -> Result<PathBuf, String> {
    let user_home = || {
        env_value(env, "HOME")
            .map(PathBuf::from)
            .ok_or_else(|| "HOME is unset".to_string())
    };
    let Some(raw) = env_value(env, HOST_HOME_ENV) else {
        return Ok(user_home()?.join(".meiva").join("host"));
    };
    let expanded = match raw.as_bytes() {
        b"~" => user_home()?,
        [b'~', b'/', rest @ ..] => {
            // A doubled slash after the tilde does not make the rest absolute.
            let slashes = rest.iter().take_while(|&&b| b == b'/').count();
            user_home()?.join(OsStr::from_bytes(&rest[slashes..]))
        }
        [b'~', ..] => {
            return Err(format!(
                "{HOST_HOME_ENV} must not use ~user syntax: {raw:?}"
            ))
        }
        _ => PathBuf::from(raw),
    };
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

/// `deploy.<field>`; `host.json` names a port only to differ from its default.
fn deploy_port(deploy: &Map<String, Value>, field: &str, default: u16) -> Result<u16, String> {
    let Some(value) = deploy.get(field) else {
        return Ok(default);
    };
    value
        .as_u64()
        .and_then(|port| u16::try_from(port).ok())
        .filter(|&port| port != 0)
        .ok_or_else(|| format!("deploy.{field} must be an integer port (1..=65535)"))
}

/// Whether `ip` can be the address of one machine. The Host refuses to listen on any other.
fn names_one_machine(ip: &IpAddr) -> bool {
    let broadcast = matches!(ip, IpAddr::V4(v4) if v4.is_broadcast());
    !(ip.is_unspecified() || ip.is_multicast() || broadcast)
}

pub fn load_host_config(host_home: &Path) -> Result<HostConfig, String> {
    let config_path = host_home.join(HOST_CONFIG_FILE_NAME);
    let raw = fs::read(&config_path).map_err(|e| match e.kind() {
        ErrorKind::NotFound => format!(
            "host home {} has no host.json, which names its Host's port",
            host_home.display()
        ),
        _ => format!("failed to read {}: {e}", config_path.display()),
    })?;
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
    let (browser_port, root_port) = match obj.get("deploy") {
        None | Some(Value::Null) => (None, DEFAULT_ROOT_PORT),
        Some(Value::Object(deploy)) => (
            Some(deploy_port(deploy, "browser_port", DEFAULT_BROWSER_PORT)?),
            deploy_port(deploy, "root_port", DEFAULT_ROOT_PORT)?,
        ),
        Some(_) => {
            return Err(format!(
                "{}: deploy must be an object",
                config_path.display()
            ))
        }
    };
    let peer = obj.get("peer").and_then(Value::as_object);
    let root_ip = match peer.and_then(|p| p.get("host")) {
        None => IpAddr::V4(Ipv4Addr::LOCALHOST),
        Some(host) => host
            .as_str()
            .and_then(|raw| raw.parse().ok())
            .filter(names_one_machine)
            .ok_or_else(|| {
                format!("peer.host must be the IP address of one machine, got {host}")
            })?,
    };
    let mut peer_endpoints = BTreeMap::new();
    if let Some(endpoints) = peer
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
        root_addr: SocketAddr::new(root_ip, root_port),
        peer_endpoints,
        config_path,
    })
}

pub fn require_browser_port(cfg: &HostConfig) -> Result<u16, String> {
    cfg.browser_port.ok_or_else(|| {
        format!(
            "{} has no `deploy` section, whose `browser_port` is its Host's port",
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
        env.insert("HOME".to_string(), "/home/alice".into());
        assert_eq!(
            resolve_host_home(&env).unwrap(),
            PathBuf::from("/home/alice/.meiva/host")
        );
        env.insert(HOST_HOME_ENV.to_string(), "~/custom-host".into());
        assert_eq!(
            resolve_host_home(&env).unwrap(),
            PathBuf::from("/home/alice/custom-host")
        );
        env.insert(HOST_HOME_ENV.to_string(), "relative/host".into());
        assert!(resolve_host_home(&env).is_err());

        env.remove("HOME");
        assert!(resolve_host_home(&env).is_err());
        env.insert(HOST_HOME_ENV.to_string(), "~/custom-host".into());
        assert_eq!(resolve_host_home(&env).unwrap_err(), "HOME is unset");
        env.insert(HOST_HOME_ENV.to_string(), "/srv/host".into());
        assert_eq!(resolve_host_home(&env).unwrap(), PathBuf::from("/srv/host"));
        env.remove(HOST_HOME_ENV);
        assert_eq!(resolve_host_home(&env).unwrap_err(), "HOME is unset");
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

    #[test]
    fn host_json_ports_default_like_the_host_and_are_checked() {
        let dir = temp_dir("ports");
        let load = |text: &str| {
            fs::write(dir.join(HOST_CONFIG_FILE_NAME), text).unwrap();
            load_host_config(&dir)
        };
        let defaults = load(r#"{"node":"demo","deploy":{}}"#).unwrap();
        assert_eq!(defaults.browser_port, Some(8280));
        assert_eq!(defaults.root_addr.to_string(), "127.0.0.1:18283");

        let bare = load(r#"{"node":"demo"}"#).unwrap();
        assert!(require_browser_port(&bare)
            .unwrap_err()
            .contains("no `deploy` section"));

        for bad in [
            r#"{"deploy":{"browser_port":0}}"#,
            r#"{"deploy":{"browser_port":65536}}"#,
            r#"{"deploy":{"browser_port":-1}}"#,
            r#"{"deploy":{"browser_port":"8280"}}"#,
            r#"{"deploy":{"browser_port":null}}"#,
            r#"{"deploy":{"root_port":0}}"#,
            r#"{"deploy":[]}"#,
            r#"{"peer":{"host":"not an address"}}"#,
            r#"{"peer":{"host":7}}"#,
            r#"{"peer":{"host":"0.0.0.0"}}"#,
            r#"{"peer":{"host":"::"}}"#,
            r#"{"peer":{"host":"224.0.0.1"}}"#,
            r#"{"peer":{"host":"ff02::1"}}"#,
            r#"{"peer":{"host":"255.255.255.255"}}"#,
            r#"[]"#,
            r#"{"deploy":"#,
        ] {
            assert!(load(bad).is_err(), "{bad}");
        }
        let _ = fs::remove_dir_all(&dir);
    }
}
