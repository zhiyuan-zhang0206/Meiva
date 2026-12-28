//! Bootstrap configuration loading, bearer-token reading, and release record parsing.

use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::Read;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use serde::Deserialize;

use crate::fs_ops::{read_symlink_target, resolve_path, HostLayout};
use crate::wire::{
    validate_node_name, ReleaseRecord, DEFAULT_BROWSER_PORT, DEFAULT_HOST_PORT,
    DEFAULT_KEEP_RELEASES, DEFAULT_MIN_FREE_MB, DEFAULT_ROOT_PORT, DEFAULT_WEB_PORT,
    RELEASE_RECORD,
};

const MAX_TOKEN_BYTES: usize = 1024;
const MEIVA_TOKEN_FILE_NAME: &str = "meiva.token";
/// Matches `DEFAULT_EXTRA_PATH` in `meiva_meta_harness/host_deploy/config.py`.
const DEFAULT_EXTRA_PATH: &str = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin";

#[derive(Debug, Clone)]
pub struct RootConfig {
    pub node: String,
    pub host_home: PathBuf,
    pub user_home: PathBuf,
    pub meiva_home: PathBuf,
    pub config_path: PathBuf,
    pub agents_dir: PathBuf,
    pub local_port: u16,
    pub browser_port: u16,
    pub web_port: u16,
    pub bind_host: String,
    pub root_port: u16,
    pub host_label: String,
    pub web_label: Option<String>,
    pub keep_releases: usize,
    pub min_free_mb: u64,
    pub python_bin: PathBuf,
    pub extra_path: Option<String>,
    pub env: BTreeMap<String, String>,
    pub meiva_harness_executable: Option<PathBuf>,
}

#[derive(Debug, Deserialize)]
struct RawHostJson {
    node: String,
    #[serde(default = "default_host_port")]
    port: u16,
    #[serde(default)]
    peer: Option<RawPeerConfig>,
    #[serde(default)]
    deploy: Option<RawDeployConfig>,
    #[serde(default)]
    meiva_harness_executable: Option<PathBuf>,
}

#[derive(Debug, Deserialize)]
struct RawPeerConfig {
    #[serde(default = "default_loopback")]
    host: String,
    port: u16,
    #[serde(default)]
    protected_peer_network: Option<String>,
}

#[derive(Debug, Deserialize)]
struct RawDeployConfig {
    python_bin: PathBuf,
    host_label: String,
    #[serde(default)]
    web_label: Option<String>,
    #[serde(default = "default_browser_port")]
    browser_port: u16,
    #[serde(default = "default_web_port")]
    web_port: u16,
    #[serde(default = "default_root_port")]
    root_port: u16,
    #[serde(default = "default_keep_releases")]
    keep_releases: usize,
    #[serde(default = "default_min_free_mb")]
    min_free_mb: u64,
    #[serde(default)]
    meiva_home: Option<PathBuf>,
    #[serde(default = "default_extra_path")]
    extra_path: Option<String>,
    #[serde(default)]
    env: BTreeMap<String, String>,
}

const fn default_host_port() -> u16 {
    DEFAULT_HOST_PORT
}

fn default_extra_path() -> Option<String> {
    Some(DEFAULT_EXTRA_PATH.to_owned())
}

fn default_loopback() -> String {
    "127.0.0.1".to_owned()
}

const fn default_browser_port() -> u16 {
    DEFAULT_BROWSER_PORT
}

const fn default_web_port() -> u16 {
    DEFAULT_WEB_PORT
}

const fn default_root_port() -> u16 {
    DEFAULT_ROOT_PORT
}

const fn default_keep_releases() -> usize {
    DEFAULT_KEEP_RELEASES
}

const fn default_min_free_mb() -> u64 {
    DEFAULT_MIN_FREE_MB
}

pub fn default_agents_dir(user_home: &Path) -> PathBuf {
    if cfg!(target_os = "macos") {
        user_home.join("Library").join("LaunchAgents")
    } else {
        user_home.join(".config").join("systemd").join("user")
    }
}

/// Resolve `host_home` from explicit flag, `MEIVA_NODE_HOME`, or `<user_home>/.meiva/host`.
pub fn resolve_host_home(
    explicit: Option<PathBuf>,
    env_value: Option<&str>,
    user_home: &Path,
) -> Result<PathBuf, String> {
    if let Some(path) = explicit {
        return Ok(resolve_path(&path));
    }
    if let Some(raw) = env_value {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            let expanded = if let Some(rest) = trimmed.strip_prefix("~/") {
                user_home.join(rest)
            } else if trimmed == "~" {
                user_home.to_path_buf()
            } else {
                PathBuf::from(trimmed)
            };
            if !expanded.is_absolute() {
                return Err(format!(
                    "MEIVA_NODE_HOME must be an absolute path, got {trimmed:?}"
                ));
            }
            return Ok(resolve_path(&expanded));
        }
    }
    Ok(resolve_path(&user_home.join(".meiva").join("host")))
}

fn parse_cidr(raw: &str) -> Result<(IpAddr, u8), String> {
    let (addr_s, prefix_s) = raw
        .split_once('/')
        .ok_or_else(|| format!("Invalid CIDR network: {raw:?}"))?;
    let addr: IpAddr = addr_s
        .parse()
        .map_err(|_| format!("Invalid CIDR address: {raw:?}"))?;
    let prefix: u8 = prefix_s
        .parse()
        .map_err(|_| format!("Invalid CIDR prefix: {raw:?}"))?;
    let max_bits = match addr {
        IpAddr::V4(_) => 32,
        IpAddr::V6(_) => 128,
    };
    if prefix > max_bits {
        return Err(format!("CIDR prefix out of range: {raw:?}"));
    }
    Ok((addr, prefix))
}

fn ip_in_cidr(addr: IpAddr, net: IpAddr, prefix: u8) -> bool {
    match (addr, net) {
        (IpAddr::V4(a), IpAddr::V4(n)) => {
            if prefix == 0 {
                return true;
            }
            let mask = u32::MAX << (32 - prefix);
            (u32::from(a) & mask) == (u32::from(n) & mask)
        }
        (IpAddr::V6(a), IpAddr::V6(n)) => {
            if prefix == 0 {
                return true;
            }
            let mask = u128::MAX << (128 - prefix);
            (u128::from(a) & mask) == (u128::from(n) & mask)
        }
        _ => false,
    }
}

fn is_global_v4(addr: Ipv4Addr) -> bool {
    !(addr.is_private()
        || addr.is_loopback()
        || addr.is_link_local()
        || addr.is_broadcast()
        || addr.is_documentation()
        || addr.is_unspecified()
        || addr.is_multicast()
        || matches!(addr.octets(), [100, 64..=127, _, _]))
}

fn is_global_v6(addr: Ipv6Addr) -> bool {
    let seg0 = addr.segments()[0];
    let is_unique_local = (seg0 & 0xfe00) == 0xfc00;
    let is_link_local = (seg0 & 0xffc0) == 0xfe80;
    !(addr.is_loopback()
        || addr.is_unspecified()
        || addr.is_multicast()
        || is_unique_local
        || is_link_local)
}

/// Validate plaintext peer bind host matching `meiva_meta_harness/fleet/config.py`.
pub fn validate_peer_bind(host: &str, protected_network: Option<&str>) -> Result<IpAddr, String> {
    let addr: IpAddr = host
        .parse()
        .map_err(|_| format!("Invalid peer.host IP address: {host:?}"))?;
    if addr.is_loopback() {
        return Ok(addr);
    }
    let Some(net_raw) = protected_network else {
        return Err(
            "Plaintext peer listener must bind to loopback or its protected peer network"
                .to_owned(),
        );
    };
    let (net_addr, prefix) = parse_cidr(net_raw)?;
    let is_global = match addr {
        IpAddr::V4(v4) => is_global_v4(v4),
        IpAddr::V6(v6) => is_global_v6(v6),
    };
    if !ip_in_cidr(addr, net_addr, prefix)
        || is_global
        || addr.is_multicast()
        || addr.is_unspecified()
    {
        return Err(
            "Plaintext peer listener must bind to loopback or its protected peer network"
                .to_owned(),
        );
    }
    Ok(addr)
}

/// Load `RootConfig` from `<host_home>/host.json` with optional `agents_dir` override.
pub fn load_root_config(
    host_home: &Path,
    user_home: &Path,
    agents_dir_override: Option<PathBuf>,
) -> Result<RootConfig, String> {
    let resolved_host = resolve_path(host_home);
    let resolved_user = resolve_path(user_home);
    let config_path = resolved_host.join("host.json");
    if !config_path.is_file() {
        return Err(format!(
            "Host config does not exist: {}",
            config_path.display()
        ));
    }
    let raw_text = fs::read_to_string(&config_path)
        .map_err(|err| format!("Failed reading {}: {err}", config_path.display()))?;
    let parsed: RawHostJson = serde_json::from_str(&raw_text)
        .map_err(|err| format!("Invalid {}: {err}", config_path.display()))?;
    let node = validate_node_name(&parsed.node)?;
    let deploy = parsed
        .deploy
        .ok_or_else(|| format!("{} has no deploy section", config_path.display()))?;
    if deploy.host_label.is_empty() {
        return Err("deploy.host_label must be non-empty".to_owned());
    }
    if deploy.keep_releases < 1 || deploy.keep_releases > 20 {
        return Err(format!(
            "deploy.keep_releases must be in 1..=20, got {}",
            deploy.keep_releases
        ));
    }
    if deploy.min_free_mb < 128 {
        return Err(format!(
            "deploy.min_free_mb must be >= 128, got {}",
            deploy.min_free_mb
        ));
    }
    let mut ports = vec![
        ("port", parsed.port),
        ("deploy.browser_port", deploy.browser_port),
        ("deploy.web_port", deploy.web_port),
        ("deploy.root_port", deploy.root_port),
    ];
    ports.extend(parsed.peer.iter().map(|peer| ("peer.port", peer.port)));
    if let Some((name, _)) = ports.iter().find(|(_, port)| *port == 0) {
        return Err(format!("{name} must be in 1..=65535, got 0"));
    }
    if deploy.web_port == deploy.browser_port {
        return Err(format!(
            "deploy.web_port ({}) must be distinct from deploy.browser_port",
            deploy.web_port
        ));
    }
    for (name, port) in [
        ("local port", parsed.port),
        ("browser_port", deploy.browser_port),
        ("web_port", deploy.web_port),
    ] {
        if deploy.root_port == port {
            return Err(format!(
                "deploy.root_port ({port}) must be distinct from {name}"
            ));
        }
    }
    let bind_host = match &parsed.peer {
        None => "127.0.0.1".to_owned(),
        Some(peer) => {
            if deploy.root_port == peer.port {
                return Err(format!(
                    "deploy.root_port ({}) must be distinct from peer.port",
                    deploy.root_port
                ));
            }
            if peer.port == parsed.port {
                return Err("local and peer listeners must have distinct ports".to_owned());
            }
            let _ = validate_peer_bind(&peer.host, peer.protected_peer_network.as_deref())?;
            peer.host.clone()
        }
    };
    let meiva_home = deploy
        .meiva_home
        .map_or_else(|| resolved_user.join(".meiva"), |p| resolve_path(&p));
    let agents_dir = agents_dir_override.unwrap_or_else(|| default_agents_dir(&resolved_user));
    Ok(RootConfig {
        node,
        host_home: resolved_host,
        user_home: resolved_user,
        meiva_home,
        config_path,
        agents_dir,
        local_port: parsed.port,
        browser_port: deploy.browser_port,
        web_port: deploy.web_port,
        bind_host,
        root_port: deploy.root_port,
        host_label: deploy.host_label,
        web_label: deploy.web_label,
        keep_releases: deploy.keep_releases,
        min_free_mb: deploy.min_free_mb,
        python_bin: deploy.python_bin,
        extra_path: deploy.extra_path,
        env: deploy.env,
        meiva_harness_executable: parsed.meiva_harness_executable,
    })
}

/// Reload `<host_home>/host.json` and refuse changes that rename this running node.
pub fn reload_root_config(startup: &RootConfig) -> Result<RootConfig, String> {
    let fresh = load_root_config(
        &startup.host_home,
        &startup.user_home,
        Some(startup.agents_dir.clone()),
    )?;
    if fresh.node != startup.node {
        return Err(format!(
            "host.json names this host {}, but its services and meiva-root were installed as {}",
            fresh.node, startup.node
        ));
    }
    Ok(fresh)
}

/// Strictly read `<host_home>/meiva.token` without following symlinks.
///
/// Returns `None` if missing, a symlink, non-regular, group/world accessible, oversized,
/// non-ASCII, empty, or containing internal whitespace.
pub fn read_bearer_token(host_home: &Path) -> Option<String> {
    let token_path = host_home.join(MEIVA_TOKEN_FILE_NAME);
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(token_path)
        .ok()?;
    let meta = file.metadata().ok()?;
    if !meta.is_file() || (meta.mode() & 0o077) != 0 {
        return None;
    }
    let mut buf = Vec::new();
    let mut limited = (&mut file).take((MAX_TOKEN_BYTES + 1) as u64);
    limited.read_to_end(&mut buf).ok()?;
    if buf.len() > MAX_TOKEN_BYTES {
        return None;
    }
    if !buf.is_ascii() {
        return None;
    }
    let text = std::str::from_utf8(&buf).ok()?.trim();
    if !(32..=256).contains(&text.len())
        || !text
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'~' | b'-'))
    {
        return None;
    }
    Some(text.to_owned())
}

/// Read and validate `<release_dir>/.meiva-release.json`.
///
/// Returns `Ok(None)` when the record file does not exist and `Err` when it exists but is invalid.
pub fn read_release_record(release_dir: &Path) -> Result<Option<ReleaseRecord>, String> {
    let path = release_dir.join(RELEASE_RECORD);
    let raw = match fs::read_to_string(&path) {
        Ok(content) => content,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(format!("{}: {err}", path.display())),
    };
    ReleaseRecord::parse_strict(&raw, &path.display().to_string()).map(Some)
}

/// Capture the commit SHA loaded by this process once at startup.
///
/// Mirrors Python `LoadedCommit.capture()`: prefers a non-empty compile-time
/// `MEIVA_ROOT_SHA`, then reads `.meiva-release.json` from `<release>` when the
/// un-canonicalized `argv[0]` sits inside `<release>/rust-bin/`, and finally
/// falls back to `<host_home>/current/.meiva-release.json`.
pub fn capture_root_sha(
    compiled_sha: Option<&str>,
    argv0: Option<&Path>,
    host_home: &Path,
) -> Option<String> {
    if let Some(raw) = compiled_sha.map(str::trim).filter(|s| !s.is_empty()) {
        return Some(raw.to_owned());
    }
    if let Some(exe) = argv0 {
        if let Some(bin_dir) = exe.parent() {
            if bin_dir.file_name().and_then(|n| n.to_str()) == Some("rust-bin") {
                if let Some(raw_release) = bin_dir.parent() {
                    let release_dir = if raw_release.as_os_str().is_empty() {
                        Path::new(".")
                    } else {
                        raw_release
                    };
                    if let Ok(Some(record)) = read_release_record(release_dir) {
                        return Some(record.commit);
                    }
                }
            }
        }
    }
    let current = HostLayout::new(host_home.to_path_buf()).current_link();
    let target = read_symlink_target(&current)?;
    read_release_record(&target)
        .ok()
        .flatten()
        .map(|record| record.commit)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    static SEQ: AtomicU64 = AtomicU64::new(0);

    fn temp_dir(label: &str) -> PathBuf {
        let id = SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "meiva-root-config-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("mkdir");
        dir
    }

    #[test]
    fn minimal_host_json_applies_python_defaults_including_host_port() {
        let root = temp_dir("defaults");
        let host_home = root.join("host");
        let user_home = root.join("user");
        fs::create_dir_all(&host_home).expect("mkdir host");
        fs::create_dir_all(&user_home).expect("mkdir user");
        fs::write(
            host_home.join("host.json"),
            r#"{
                "node": "demo",
                "cluster": "test",
                "deploy": {
                    "python_bin": "/opt/toolchain/bin/interpreter",
                    "host_label": "meiva.host.demo"
                }
            }"#,
        )
        .expect("write host.json");

        let cfg = load_root_config(&host_home, &user_home, None).expect("minimal config loads");
        assert_eq!(cfg.local_port, DEFAULT_HOST_PORT);
        assert_eq!(cfg.browser_port, DEFAULT_BROWSER_PORT);
        assert_eq!(cfg.web_port, DEFAULT_WEB_PORT);
        assert_eq!(cfg.root_port, DEFAULT_ROOT_PORT);
        assert_eq!(cfg.keep_releases, DEFAULT_KEEP_RELEASES);
        assert_eq!(cfg.min_free_mb, DEFAULT_MIN_FREE_MB);
        assert_eq!(cfg.bind_host, "127.0.0.1");
        assert_eq!(cfg.web_label, None);
        assert_eq!(cfg.extra_path.as_deref(), Some(DEFAULT_EXTRA_PATH));
        assert!(cfg.env.is_empty());
        assert_eq!(cfg.meiva_harness_executable, None);
        assert_eq!(cfg.meiva_home, resolve_path(&user_home).join(".meiva"));

        // Omitting `peer.host` and `peer.protected_peer_network` defaults to loopback.
        fs::write(
            host_home.join("host.json"),
            r#"{
                "node": "demo",
                "peer": { "port": 18282 },
                "deploy": {
                    "python_bin": "/opt/toolchain/bin/interpreter",
                    "host_label": "meiva.host.demo"
                }
            }"#,
        )
        .expect("write host.json with peer");
        let cfg = load_root_config(&host_home, &user_home, None).expect("peer default loads");
        assert_eq!(cfg.local_port, DEFAULT_HOST_PORT);
        assert_eq!(cfg.bind_host, "127.0.0.1");

        // Defaulted top-level `port` still participates in port-collision checks.
        fs::write(
            host_home.join("host.json"),
            r#"{
                "node": "demo",
                "peer": { "port": 18281 },
                "deploy": {
                    "python_bin": "/opt/toolchain/bin/interpreter",
                    "host_label": "meiva.host.demo"
                }
            }"#,
        )
        .expect("write colliding host.json");
        let err = load_root_config(&host_home, &user_home, None).expect_err("collision rejected");
        assert!(err.contains("distinct ports"), "{err}");

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn ports_that_no_two_servers_can_share_are_refused() {
        let root = temp_dir("ports");
        for (ports, reason) in [
            (r#""web_port": 8280, "browser_port": 8280"#, "distinct from"),
            (r#""web_port": 18283"#, "distinct from"),
            (r#""browser_port": 18283"#, "distinct from"),
            (r#""root_port": 0"#, "deploy.root_port must be in 1..=65535"),
            (r#""web_port": 0"#, "deploy.web_port must be in 1..=65535"),
        ] {
            let text = format!(
                r#"{{"node": "demo", "deploy": {{"python_bin": "/opt/python",
                    "host_label": "meiva.host.demo", {ports}}}}}"#
            );
            fs::write(root.join("host.json"), text).expect("write host.json");
            let err = load_root_config(&root, &root, None).expect_err(ports);
            assert!(err.contains(reason), "{ports}: {err}");
        }
        let peer = r#"{"node": "demo", "peer": {"port": 0},
            "deploy": {"python_bin": "/opt/python", "host_label": "meiva.host.demo"}}"#;
        fs::write(root.join("host.json"), peer).expect("write host.json");
        let err = load_root_config(&root, &root, None).expect_err("peer port 0");
        assert!(err.contains("peer.port must be in 1..=65535"), "{err}");
        let _ = fs::remove_dir_all(&root);
    }
}
