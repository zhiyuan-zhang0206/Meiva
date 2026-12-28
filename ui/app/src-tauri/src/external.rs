//! External links leave the app.
//!
//! The app has no tabs, so every link that is not the console itself is
//! handed off through this fallback chain:
//!
//! 1. the cluster's own headed Chrome (`meiva-browser`), when its browser-MCP
//!    unix socket is present locally — the link lands in the browser the agents
//!    already drive, logged into the sites the user signed into;
//! 2. otherwise the system default browser.
//!
//! No cross-machine forwarding: a link is opened on the machine that clicked it.

use tauri::Url;
use tauri_plugin_opener::OpenerExt;

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
use std::path::{Path, PathBuf};

/// Open `raw` outside the app without holding the webview's UI thread while
/// the browser-MCP fallback waits on its socket.
///
/// This command crosses from web content into an OS action, so it accepts only
/// ordinary web links plus the two user-agent schemes the console may render.
/// In particular, a compromised page cannot ask the app to open `file:` or a
/// custom executable protocol.
pub fn open_external<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
    raw: &str,
) -> Result<(), String> {
    let url = allowed_external_url(raw)
        .ok_or_else(|| format!("'{raw}' is not an allowed external URL"))?;
    let app = app.clone();
    std::thread::spawn(move || {
        if matches!(url.scheme(), "http" | "https") && open_in_cluster_chrome(url.as_str()) {
            log::info!("external link -> meiva-browser new tab");
            return;
        }
        log::info!("external link -> system browser");
        if let Err(err) = app.opener().open_url(url.as_str(), None::<&str>) {
            log::error!(
                "could not open a {} link in the system browser: {}",
                url.scheme(),
                failure_kind(&err)
            );
        }
    });
    Ok(())
}

/// What went wrong, without the opener's own text: it quotes the link, which may carry a secret.
fn failure_kind(err: &tauri_plugin_opener::Error) -> String {
    match err {
        tauri_plugin_opener::Error::Io(err) => err.kind().to_string(),
        _ => "the opener refused it".to_string(),
    }
}

fn allowed_external_url(raw: &str) -> Option<Url> {
    let url = Url::parse(raw).ok()?;
    matches!(url.scheme(), "http" | "https" | "mailto" | "tel").then_some(url)
}

/// Ask the local browser-MCP daemon for a new tab. `true` when it accepted.
#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn open_in_cluster_chrome(url: &str) -> bool {
    use std::io::{BufRead, BufReader, Write};
    use std::os::unix::net::UnixStream;
    use std::time::Duration;

    let Some(socket) = browser_mcp_socket() else {
        return false;
    };
    let Ok(mut stream) = UnixStream::connect(&socket) else {
        return false;
    };
    // The daemon is local and single-purpose; a hung one must not hold the
    // click hostage, so both directions are bounded.
    let timeout = Some(Duration::from_secs(4));
    if stream.set_read_timeout(timeout).is_err() || stream.set_write_timeout(timeout).is_err() {
        return false;
    }
    // browser-MCP line protocol, see meiva_meta_harness/desktop/browser/protocol.py.
    let request = new_page_request(1, url);
    if writeln!(stream, "{request}").is_err() || stream.flush().is_err() {
        return false;
    }
    let mut line = String::new();
    if BufReader::new(&stream).read_line(&mut line).is_err() {
        return false;
    }
    response_ok(&line)
}

/// Mobile has no cluster Chrome to hand a tab to.
#[cfg(not(all(unix, not(target_os = "android"), not(target_os = "ios"))))]
fn open_in_cluster_chrome(_url: &str) -> bool {
    false
}

#[cfg(all(test, unix, not(target_os = "android"), not(target_os = "ios")))]
const MCP_SUN_PATH_MAX: usize = 100;

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn fallback_dir_for_uid(uid: u32) -> PathBuf {
    Path::new("/tmp").join(format!("meiva-mcp-{uid}"))
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn current_uid() -> u32 {
    // SAFETY: getuid takes no arguments and has no memory to manage.
    unsafe { libc::getuid() }
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn lexical_normalize(path: &Path) -> PathBuf {
    use std::path::Component;

    let mut result = PathBuf::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => {
                let _ = result.pop();
            }
            other => result.push(other.as_os_str()),
        }
    }
    result
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn resolved_home_path(host_home: &Path) -> PathBuf {
    if let Ok(resolved) = std::fs::canonicalize(host_home) {
        return resolved;
    }
    let mut suffix = Vec::new();
    let mut current = host_home;
    while let Some(parent) = current.parent() {
        let Some(name) = current.file_name() else {
            break;
        };
        suffix.push(name.to_os_string());
        if let Ok(mut resolved) = std::fs::canonicalize(parent) {
            for part in suffix.into_iter().rev() {
                resolved.push(part);
            }
            return lexical_normalize(&resolved);
        }
        current = parent;
    }
    lexical_normalize(host_home)
}

/// First 12 hex digits of the SHA-256 of the resolved host home, matching
/// `base.paths._mcp_home_digest`.
#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn host_home_digest(host_home: &Path) -> String {
    use sha2::{Digest, Sha256};

    let resolved = resolved_home_path(host_home);
    let mut hasher = Sha256::new();
    hasher.update(resolved.to_string_lossy().as_bytes());
    format!("{:x}", hasher.finalize())[..12].to_string()
}

#[cfg(all(test, unix, not(target_os = "android"), not(target_os = "ios")))]
fn chrome_mcp_socket_path(host_home: &Path, cdp_port: u16, fallback_dir: &Path) -> PathBuf {
    let natural = host_home
        .join("run")
        .join(format!("chrome-mcp.{cdp_port}.sock"));
    if natural.to_string_lossy().len() <= MCP_SUN_PATH_MAX {
        return natural;
    }
    fallback_dir.join(format!(
        "chrome-{cdp_port}-{}.sock",
        host_home_digest(host_home)
    ))
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn matching_entries(dir: &Path, matches: impl Fn(&str) -> bool) -> Vec<PathBuf> {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut found: Vec<PathBuf> = entries
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| {
            path.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(&matches)
        })
        .collect();
    found.sort();
    found
}

/// The browser-MCP socket candidates for `host_home`, natural sockets first,
/// then the `/tmp` fallback directory for long homes. Mirrors
/// `base.paths.chrome_mcp_socket_candidates`.
#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn browser_mcp_socket_candidates(host_home: &Path, fallback_dir: &Path) -> Vec<PathBuf> {
    let mut found = matching_entries(&host_home.join("run"), |name| {
        name.starts_with("chrome-mcp.") && name.ends_with(".sock")
    });
    let suffix = format!("-{}.sock", host_home_digest(host_home));
    found.extend(matching_entries(fallback_dir, |name| {
        name.starts_with("chrome-") && name.ends_with(&suffix)
    }));
    found
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn browser_mcp_socket() -> Option<PathBuf> {
    let home = crate::host_home::host_home().ok()?;
    let fallback = fallback_dir_for_uid(current_uid());
    browser_mcp_socket_candidates(&home, &fallback)
        .into_iter()
        .next()
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
#[derive(serde::Serialize)]
struct BrowserMcpNewPageArgs<'a> {
    url: &'a str,
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
#[derive(serde::Serialize)]
struct BrowserMcpNewPageRequest<'a> {
    id: u64,
    method: &'static str,
    tool: &'static str,
    args: BrowserMcpNewPageArgs<'a>,
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn new_page_request(id: u64, url: &str) -> String {
    serde_json::to_string(&BrowserMcpNewPageRequest {
        id,
        method: "call_tool",
        tool: "new_page",
        args: BrowserMcpNewPageArgs { url },
    })
    .expect("browser-MCP new_page request is serializable")
}

#[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
fn response_ok(line: &str) -> bool {
    serde_json::from_str::<serde_json::Value>(line)
        .ok()
        .and_then(|value| value.get("ok").and_then(serde_json::Value::as_bool))
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::{allowed_external_url, failure_kind};

    #[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
    use std::path::{Path, PathBuf};

    #[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
    use super::{
        browser_mcp_socket_candidates, chrome_mcp_socket_path, host_home_digest, new_page_request,
        response_ok,
    };

    #[test]
    fn a_failed_link_is_logged_without_its_address() {
        let quoted = "Launcher \"open\" \"https://example.com/?key=fixture\" failed";
        let io = std::io::Error::new(std::io::ErrorKind::NotFound, quoted);
        assert_eq!(failure_kind(&io.into()), "entity not found");

        let forbidden = tauri_plugin_opener::Error::ForbiddenUrl {
            url: "https://example.com/?key=fixture".to_string(),
            with: None,
        };
        assert_eq!(failure_kind(&forbidden), "the opener refused it");
    }

    #[test]
    fn external_links_are_confined_to_user_agent_schemes() {
        for allowed in [
            "https://example.com/path",
            "http://box.local:8290/",
            "mailto:user@example.com",
            "tel:+12025550123",
        ] {
            assert!(allowed_external_url(allowed).is_some(), "{allowed}");
        }
        for rejected in [
            "file:///etc/passwd",
            "javascript:alert(1)",
            "meiva-exec://command",
            "not a URL",
        ] {
            assert!(allowed_external_url(rejected).is_none(), "{rejected}");
        }
    }

    #[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
    fn fixture(name: &str) -> serde_json::Value {
        let raw = match name {
            "paths" => {
                include_str!("../../../../base/paths/tests/fixtures/chrome_mcp_socket_cases.json")
            }
            "protocol" => include_str!(
                "../../../../meiva_meta_harness/desktop/browser/tests/browser_mcp_daemon/fixtures/browser_mcp_protocol.json"
            ),
            other => panic!("unknown fixture {other}"),
        };
        serde_json::from_str(raw).expect("shared fixture must parse")
    }

    #[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
    #[test]
    fn browser_mcp_socket_paths_match_the_shared_cases() {
        let document = fixture("paths");
        let uid = super::current_uid();
        let fallback = super::fallback_dir_for_uid(uid);
        assert_eq!(
            document["sun_path_max"].as_u64(),
            Some(super::MCP_SUN_PATH_MAX as u64)
        );
        for case in document["cases"].as_array().expect("cases") {
            let name = case["name"].as_str().expect("name");
            let home = Path::new(case["home"].as_str().expect("home"));
            let port = case["cdp_port"].as_u64().expect("port") as u16;
            let actual = chrome_mcp_socket_path(home, port, &fallback);
            let expected = PathBuf::from(
                case["socket_path"]
                    .as_str()
                    .expect("socket_path")
                    .replace("{uid}", &uid.to_string()),
            );
            assert_eq!(actual, expected, "{name}");
            if case["kind"].as_str() == Some("natural") {
                let natural = home.join("run").join(format!("chrome-mcp.{port}.sock"));
                assert_eq!(actual, natural, "{name}");
                assert!(natural.to_string_lossy().len() <= super::MCP_SUN_PATH_MAX);
            } else {
                assert_eq!(
                    actual.file_name().and_then(|value| value.to_str()),
                    case["fallback_filename"].as_str(),
                    "{name}"
                );
                assert!(actual.to_string_lossy().len() <= super::MCP_SUN_PATH_MAX);
            }
        }
        let unnormalized = document["cases"]
            .as_array()
            .expect("cases")
            .iter()
            .find(|case| case["name"] == "unnormalized_home_uses_the_same_digest")
            .expect("unnormalized case");
        let canonical = document["cases"]
            .as_array()
            .expect("cases")
            .iter()
            .find(|case| case["name"] == "long_home_uses_fallback_socket")
            .expect("long case");
        assert_eq!(
            host_home_digest(Path::new(unnormalized["home"].as_str().expect("home"))),
            host_home_digest(Path::new(canonical["home"].as_str().expect("home")))
        );
    }

    #[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
    #[test]
    fn browser_mcp_protocol_matches_the_shared_cases() {
        let document = fixture("protocol");
        let request_case = &document["new_page_request"];
        let url = request_case["args"]["url"].as_str().expect("url");
        let built: serde_json::Value =
            serde_json::from_str(&new_page_request(1, url)).expect("request JSON");
        assert_eq!(&built, request_case);
        for case in document["responses"].as_array().expect("responses") {
            let name = case["name"].as_str().expect("name");
            let line = serde_json::to_string(&case["response"]).expect("response line");
            assert_eq!(
                response_ok(&line),
                case["response"]["ok"].as_bool().expect("ok"),
                "{name}"
            );
        }
        assert!(!response_ok("not json"));
        assert!(!response_ok("{\"id\":1}"));
    }

    #[cfg(all(unix, not(target_os = "android"), not(target_os = "ios")))]
    #[test]
    fn browser_mcp_candidates_scan_natural_then_fallback_digest_sockets() {
        let root = std::env::temp_dir().join(format!(
            "meiva-app-external-candidates-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let home = root.join("host-home");
        let run = home.join("run");
        let fallback = root.join("fallback");
        std::fs::create_dir_all(&run).expect("create run dir");
        std::fs::create_dir_all(&fallback).expect("create fallback dir");
        for name in ["chrome-mcp.9333.sock", "chrome-mcp.9222.sock", "other.sock"] {
            std::fs::write(run.join(name), b"").expect("write natural entry");
        }
        let digest = host_home_digest(&home);
        for name in [
            format!("chrome-9222-{digest}.sock"),
            "chrome-9222-otherdigest.sock".to_string(),
        ] {
            std::fs::write(fallback.join(name), b"").expect("write fallback entry");
        }
        let candidates = browser_mcp_socket_candidates(&home, &fallback);
        let names: Vec<String> = candidates
            .iter()
            .map(|path| path.file_name().unwrap().to_string_lossy().into_owned())
            .collect();
        assert_eq!(
            names,
            vec![
                "chrome-mcp.9222.sock".to_string(),
                "chrome-mcp.9333.sock".to_string(),
                format!("chrome-9222-{digest}.sock"),
            ]
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}
