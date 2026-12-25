//! Socket path resolution and strict RFC 9562 UUIDv7 validation.
//! Mirrors `base/paths/__init__.py`, `base/api_contracts/identity.py`,
//! `meiva_meta_harness/desktop/browser/mcp_wrapper.py`, and
//! `meiva_meta_harness/desktop/computer/mcp_wrapper.py`.

use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::ffi::OsStr;
use std::fs;
use std::path::{Component, Path, PathBuf};

pub const CHROME_MCP_SOCKET_ENV: &str = "MEIVA_CHROME_MCP_SOCKET";
pub const COMPUTER_MCP_SOCKET_ENV: &str = "MEIVA_COMPUTER_MCP_SOCKET";
pub const HOST_SDK_SOCKET_ENV: &str = "MEIVA_HOST_SDK_SOCKET";
pub const MEIVA_HOME_ENV: &str = "MEIVA_HOME";
pub const AGENT_ID_ENV: &str = "MEIVA_AGENT_ID";

pub const BROWSER_CDP_PORT: u16 = 9222;
pub const MCP_SUN_PATH_MAX: usize = 100;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BridgeKind {
    Browser,
    Computer,
}

impl BridgeKind {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw {
            "browser" | "chrome" => Ok(Self::Browser),
            "computer" | "computer_use" => Ok(Self::Computer),
            _ => Err(format!(
                "invalid --kind {raw:?}: expected 'browser' or 'computer'"
            )),
        }
    }

    pub fn server_name(self) -> &'static str {
        match self {
            Self::Browser => "chrome",
            Self::Computer => "computer_use",
        }
    }

    pub fn service_label(self) -> &'static str {
        match self {
            Self::Browser => "chrome MCP daemon",
            Self::Computer => "computer MCP daemon",
        }
    }

    pub fn socket_env_key(self) -> &'static str {
        match self {
            Self::Browser => CHROME_MCP_SOCKET_ENV,
            Self::Computer => COMPUTER_MCP_SOCKET_ENV,
        }
    }
}

/// Validate canonical RFC 9562 UUIDv7 with no leading/trailing whitespace.
/// Returns the lowercase canonical string form matching Python `str(UUID(...))`.
pub fn parse_agent_uuid(raw: &str) -> Result<String, String> {
    if raw.is_empty() || raw.trim() != raw {
        return Err("agent UUID must not have leading/trailing whitespace".to_string());
    }
    let hex: String = match raw.len() {
        36 => {
            let bytes = raw.as_bytes();
            if bytes[8] != b'-' || bytes[13] != b'-' || bytes[18] != b'-' || bytes[23] != b'-' {
                return Err(format!("invalid agent UUID: {raw:?}"));
            }
            raw.chars().filter(|c| *c != '-').collect()
        }
        32 => raw.to_string(),
        _ => return Err(format!("invalid agent UUID: {raw:?}")),
    };
    if hex.len() != 32 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(format!("invalid agent UUID: {raw:?}"));
    }
    let mut octets = [0u8; 16];
    for (i, slot) in octets.iter_mut().enumerate() {
        let pair = &hex[i * 2..i * 2 + 2];
        *slot = u8::from_str_radix(pair, 16).map_err(|_| format!("invalid agent UUID: {raw:?}"))?;
    }
    let version = (octets[6] >> 4) & 0x0f;
    let variant = octets[8] >> 6;
    if version != 7 || variant != 0b10 {
        return Err(format!(
            "agent UUID must be RFC 9562 UUIDv7, got version={version}"
        ));
    }
    Ok(format!(
        "{:02x}{:02x}{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
        octets[0], octets[1], octets[2], octets[3],
        octets[4], octets[5],
        octets[6], octets[7],
        octets[8], octets[9],
        octets[10], octets[11], octets[12], octets[13], octets[14], octets[15],
    ))
}

pub fn expand_user(raw: &str, user_home: Option<&Path>) -> PathBuf {
    if raw == "~" {
        if let Some(home) = user_home {
            return home.to_path_buf();
        }
    } else if let Some(rest) = raw.strip_prefix("~/") {
        if let Some(home) = user_home {
            return home.join(rest);
        }
    }
    PathBuf::from(raw)
}

fn lexical_normpath(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    let mut has_root = false;
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::RootDir => {
                has_root = true;
                out.push(component.as_os_str());
            }
            Component::ParentDir => {
                if has_root {
                    if out != Path::new("/") {
                        out.pop();
                    }
                } else if !out.as_os_str().is_empty()
                    && out.components().next_back() != Some(Component::ParentDir)
                {
                    out.pop();
                } else {
                    out.push("..");
                }
            }
            other => out.push(other.as_os_str()),
        }
    }
    if out.as_os_str().is_empty() {
        PathBuf::from(".")
    } else {
        out
    }
}

/// Resolve existing path prefix like Python `Path.resolve(strict=False)`.
fn resolve_non_strict(path: &Path) -> PathBuf {
    let normalized = if path.is_absolute() {
        lexical_normpath(path)
    } else {
        let base = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
        lexical_normpath(&base.join(path))
    };
    if let Ok(real) = fs::canonicalize(&normalized) {
        return real;
    }
    let mut existing = normalized.as_path();
    let mut tail = Vec::new();
    while !existing.exists() {
        match (existing.file_name(), existing.parent()) {
            (Some(name), Some(parent)) => {
                tail.push(name.to_os_string());
                existing = parent;
            }
            _ => break,
        }
    }
    let mut resolved = fs::canonicalize(existing).unwrap_or_else(|_| existing.to_path_buf());
    for part in tail.into_iter().rev() {
        resolved.push(part);
    }
    lexical_normpath(&resolved)
}

pub fn mcp_socket_fallback_dir() -> PathBuf {
    let uid = unsafe { libc::geteuid() };
    PathBuf::from(format!("/tmp/meiva-mcp-{uid}"))
}

pub fn mcp_home_digest(home: &Path, user_home: Option<&Path>) -> String {
    let expanded = expand_user(&home.to_string_lossy(), user_home);
    let resolved = resolve_non_strict(&expanded);
    let mut hasher = Sha256::new();
    hasher.update(resolved.to_string_lossy().as_bytes());
    let digest = hasher.finalize();
    let mut hex = String::with_capacity(12);
    for byte in &digest[..6] {
        use std::fmt::Write;
        let _ = write!(&mut hex, "{byte:02x}");
    }
    hex
}

pub fn mcp_socket_path(
    home: &Path,
    natural_name: &str,
    fallback_prefix: &str,
    user_home: Option<&Path>,
    fallback_dir: &Path,
) -> PathBuf {
    let natural = home.join("run").join(natural_name);
    if natural.as_os_str().as_encoded_bytes().len() <= MCP_SUN_PATH_MAX {
        return natural;
    }
    let digest = mcp_home_digest(home, user_home);
    fallback_dir.join(format!("{fallback_prefix}-{digest}.sock"))
}

pub fn chrome_mcp_socket_candidates(
    home: &Path,
    user_home: Option<&Path>,
    fallback_dir: &Path,
) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let natural_dir = home.join("run");
    if let Ok(entries) = fs::read_dir(&natural_dir) {
        let mut names: Vec<PathBuf> = entries
            .filter_map(Result::ok)
            .map(|e| e.path())
            .filter(|p| {
                p.file_name()
                    .and_then(OsStr::to_str)
                    .is_some_and(|n| n.starts_with("chrome-mcp.") && n.ends_with(".sock"))
            })
            .collect();
        names.sort();
        found.extend(names);
    }
    let digest = mcp_home_digest(home, user_home);
    let suffix = format!("-{digest}.sock");
    if let Ok(entries) = fs::read_dir(fallback_dir) {
        let mut names: Vec<PathBuf> = entries
            .filter_map(Result::ok)
            .map(|e| e.path())
            .filter(|p| {
                p.file_name()
                    .and_then(OsStr::to_str)
                    .is_some_and(|n| n.starts_with("chrome-") && n.ends_with(&suffix))
            })
            .collect();
        names.sort();
        found.extend(names);
    }
    found
}

pub fn resolve_socket_path(
    kind: BridgeKind,
    socket_arg: Option<&str>,
    home_arg: Option<&str>,
    env: &BTreeMap<String, String>,
) -> Result<PathBuf, String> {
    let user_home = env.get("HOME").filter(|s| !s.is_empty()).map(PathBuf::from);
    let user_home_ref = user_home.as_deref();

    if let Some(explicit) = socket_arg {
        return Ok(expand_user(explicit, user_home_ref));
    }
    if let Some(explicit) = env.get(kind.socket_env_key()).filter(|s| !s.is_empty()) {
        return Ok(expand_user(explicit, user_home_ref));
    }

    let home = if let Some(explicit_home) = home_arg {
        expand_user(explicit_home, user_home_ref)
    } else if let Some(host_sock) = env.get(HOST_SDK_SOCKET_ENV).filter(|s| !s.is_empty()) {
        if let Some(meiva_home) = env.get(MEIVA_HOME_ENV).filter(|s| !s.is_empty()) {
            expand_user(meiva_home, user_home_ref)
        } else {
            let owner = expand_user(host_sock, user_home_ref);
            let parent = owner.parent().unwrap_or_else(|| Path::new("/"));
            if parent.file_name() == Some(OsStr::new("run")) {
                parent.parent().unwrap_or(parent).to_path_buf()
            } else {
                parent.to_path_buf()
            }
        }
    } else if let Some(meiva_home) = env.get(MEIVA_HOME_ENV).filter(|s| !s.is_empty()) {
        expand_user(meiva_home, user_home_ref)
    } else if let Some(home) = user_home_ref {
        home.join(".meiva")
    } else {
        return Err("cannot determine MEIVA_HOME (HOME is unset)".to_string());
    };

    let fallback_dir = mcp_socket_fallback_dir();
    match kind {
        BridgeKind::Browser => {
            let candidates = chrome_mcp_socket_candidates(&home, user_home_ref, &fallback_dir);
            if let Some(first) = candidates.into_iter().next() {
                Ok(first)
            } else {
                Ok(mcp_socket_path(
                    &home,
                    &format!("chrome-mcp.{BROWSER_CDP_PORT}.sock"),
                    &format!("chrome-{BROWSER_CDP_PORT}"),
                    user_home_ref,
                    &fallback_dir,
                ))
            }
        }
        BridgeKind::Computer => Ok(mcp_socket_path(
            &home,
            "computer-mcp.sock",
            "computer",
            user_home_ref,
            &fallback_dir,
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env_map(pairs: &[(&str, &str)]) -> BTreeMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
            .collect()
    }

    #[test]
    fn validates_uuid_v7_strictly() {
        let valid = "0198C1A0-0000-7000-8000-000000000001";
        assert_eq!(
            parse_agent_uuid(valid).unwrap(),
            "0198c1a0-0000-7000-8000-000000000001"
        );
        // Reject v4
        assert!(parse_agent_uuid("00000000-0000-4000-8000-000000000001").is_err());
        // Reject whitespace
        assert!(parse_agent_uuid(" 0198c1a0-0000-7000-8000-000000000001").is_err());
        // Reject bad variant (top two bits 11 instead of 10)
        assert!(parse_agent_uuid("0198c1a0-0000-7000-c000-000000000001").is_err());
    }

    #[test]
    fn socket_resolution_precedence() {
        let env = env_map(&[
            ("HOME", "/Users/alice"),
            (CHROME_MCP_SOCKET_ENV, "/tmp/env-chrome.sock"),
            (COMPUTER_MCP_SOCKET_ENV, "/tmp/env-comp.sock"),
            (HOST_SDK_SOCKET_ENV, "/tmp/node/run/host-sdk.sock"),
        ]);
        assert_eq!(
            resolve_socket_path(BridgeKind::Browser, Some("/tmp/arg.sock"), None, &env).unwrap(),
            PathBuf::from("/tmp/arg.sock")
        );
        assert_eq!(
            resolve_socket_path(BridgeKind::Browser, None, None, &env).unwrap(),
            PathBuf::from("/tmp/env-chrome.sock")
        );
        assert_eq!(
            resolve_socket_path(BridgeKind::Computer, None, None, &env).unwrap(),
            PathBuf::from("/tmp/env-comp.sock")
        );
        let env_no_explicit = env_map(&[
            ("HOME", "/Users/alice"),
            (HOST_SDK_SOCKET_ENV, "/tmp/node/run/host-sdk.sock"),
        ]);
        assert_eq!(
            resolve_socket_path(BridgeKind::Computer, None, None, &env_no_explicit).unwrap(),
            PathBuf::from("/tmp/node/run/computer-mcp.sock")
        );
    }

    #[test]
    fn long_home_uses_sha256_fallback() {
        let long_home = PathBuf::from("/tmp").join("a".repeat(120));
        let fallback = PathBuf::from("/tmp/meiva-mcp-test");
        let resolved =
            mcp_socket_path(&long_home, "computer-mcp.sock", "computer", None, &fallback);
        let name = resolved.file_name().unwrap().to_string_lossy();
        assert!(name.starts_with("computer-"));
        assert!(name.ends_with(".sock"));
        assert_eq!(name.len(), "computer-".len() + 12 + ".sock".len());
        assert_eq!(resolved.parent().unwrap(), fallback);
    }

    #[test]
    fn lexical_normpath_preserves_root_dir() {
        assert_eq!(
            lexical_normpath(Path::new("/../foo")),
            PathBuf::from("/foo")
        );
        assert_eq!(
            lexical_normpath(Path::new("/../../a/./b/../c")),
            PathBuf::from("/a/c")
        );
        assert_eq!(lexical_normpath(Path::new("../a")), PathBuf::from("../a"));
        assert_eq!(
            lexical_normpath(Path::new("../../a")),
            PathBuf::from("../../a")
        );
    }

    mod proptests {
        use super::*;
        use proptest::prelude::*;

        proptest! {
            #[test]
            fn arbitrary_uuid_inputs_never_panic(s in "\\PC{0,80}") {
                if let Ok(canon) = parse_agent_uuid(&s) {
                    prop_assert_eq!(canon.len(), 36);
                    prop_assert_eq!(canon.as_bytes()[14], b'7');
                    let var = canon.as_bytes()[19];
                    prop_assert!(matches!(var, b'8' | b'9' | b'a' | b'b'));
                    prop_assert_eq!(parse_agent_uuid(&canon).unwrap(), canon);
                }
            }
        }
    }
}
