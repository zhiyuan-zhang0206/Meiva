//! Endpoint resolution and the same-window navigation allow list.
//!
//! One fact about the cluster shape drives everything here: the Agent Host browser
//! port is a **single origin** serving the console, the gateway API and SSE, so the
//! entry and the gateway are the same origin by default. The session cookie is
//! host-only, so an entry page and a gateway on different hosts leave the cookie on
//! the wrong host and login loops. A pinned gateway (advanced override, or a legacy
//! two-port cluster discovered from `.env`) remains supported.
//!
//! Same-window navigation is confined to the entry and gateway origins.

use std::net::ToSocketAddrs;

use tauri::Url;

use crate::settings::Settings;

/// Port of the single-origin front door (entry and gateway share it).
pub const SINGLE_ORIGIN_PORT: u16 = 18280;

/// Legacy two-port cluster: the web console gate and the gateway API.
const LEGACY_GATE_PORT: u16 = 3000;
const LEGACY_GATEWAY_PORT: u16 = 8000;

/// The pair of URLs the app talks to.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Endpoints {
    /// The gate — what the main window loads.
    pub entry: Url,
    /// The gateway — what the injected scripts call for auth and SSE.
    pub gateway: Url,
}

/// Parse a user-supplied server address.
///
/// A bare host (`box.local`, `10.0.0.3`) or `host:port` is accepted and
/// completed into `http://<host>:<port or 18280>`; anything with a scheme is
/// parsed as-is. Returns `None` for input that cannot become an http(s) URL.
pub fn parse_entry(raw: &str) -> Option<Url> {
    let raw = raw.trim().trim_end_matches('/');
    if raw.is_empty() {
        return None;
    }
    let scheme_supplied = raw.contains("://");
    let candidate = if scheme_supplied {
        raw.to_string()
    } else {
        format!("http://{raw}")
    };
    let mut url = Url::parse(&candidate).ok()?;
    if !matches!(url.scheme(), "http" | "https") {
        return None;
    }
    url.host_str()?;
    // A bare host means the single origin's own port, not the scheme default:
    // someone typing `box.local` into the onboarding field means the console,
    // and the console is not on port 80.
    if url.port().is_none() && !scheme_supplied {
        url.set_port(Some(SINGLE_ORIGIN_PORT)).ok()?;
    }
    Some(url)
}

/// Canonicalize the primary server field before persisting it.
///
/// A cluster has one user-facing origin. A bare host or an `http` URL without a
/// port gets the single-origin port; an `https` URL without a port keeps the
/// scheme default (a public domain); any explicit port is kept as entered.
#[cfg(any(target_os = "android", test))]
pub(crate) fn normalize_entry_address(raw: &str) -> Result<String, String> {
    normalize_address(raw)
}

/// Canonicalize the optional advanced gateway override before persisting it.
#[cfg(any(target_os = "android", test))]
pub(crate) fn normalize_gateway_address(raw: &str) -> Result<String, String> {
    normalize_address(raw)
}

#[cfg(any(target_os = "android", test))]
fn normalize_address(raw: &str) -> Result<String, String> {
    let raw = raw.trim();
    let candidate = if raw.contains("://") {
        raw.to_string()
    } else {
        format!("http://{raw}")
    };
    let mut url = Url::parse(&candidate)
        .ok()
        .filter(|url| matches!(url.scheme(), "http" | "https") && url.host_str().is_some())
        .ok_or_else(|| format!("'{raw}' is not a server address"))?;

    if url.port().is_none() && url.scheme() == "http" {
        url.set_port(Some(SINGLE_ORIGIN_PORT))
            .expect("HTTP(S) URLs with a host can carry a port");
    }

    // Onboarding stores origins, not deep links: the window must always load
    // the console root and derive its gateway from the same authority.
    url.set_username("")
        .expect("HTTP(S) URLs with a host can remove a username");
    url.set_password(None)
        .expect("HTTP(S) URLs with a host can remove a password");
    url.set_path("");
    url.set_query(None);
    url.set_fragment(None);
    Ok(url.to_string())
}

/// The gateway that goes with an entry URL: the entry's own origin.
pub fn derive_gateway(entry: &Url) -> Url {
    derive_gateway_with_port(entry, entry.port())
}

fn derive_gateway_with_port(entry: &Url, port: Option<u16>) -> Url {
    let mut gateway = entry.clone();
    gateway.set_path("");
    gateway.set_query(None);
    gateway.set_fragment(None);
    // set_port only fails for cannot-be-a-base URLs, which parse_entry rejects.
    let _ = gateway.set_port(port);
    gateway
}

/// Derive the console entry that goes with a gateway URL: the same origin, except
/// that a legacy gateway port maps back to its console port.
fn derive_entry_from_gateway(gateway: &Url) -> Url {
    let mut entry = gateway.clone();
    entry.set_path("");
    entry.set_query(None);
    entry.set_fragment(None);
    if gateway.port() == Some(LEGACY_GATEWAY_PORT) {
        let _ = entry.set_port(Some(LEGACY_GATE_PORT));
    }
    entry
}

/// Discover the cluster's entry (gate) and gateway URLs from a desktop host's
/// `.env` text (`$MEIVA_HOME/.env`).
///
/// * **Gateway host** (`MEIVA_MACHINE_SERVE_GATEWAY=true`): the gate and gateway
///   run locally on this machine. The entry URL comes from
///   `MEIVA_FRONTEND_HEALTHCHECK_URL` (default `http://localhost:18280/`), and
///   the gateway is that same origin unless `MEIVA_GATEWAY_PORT` pins another port.
/// * **Agent Runner host** (`MEIVA_MACHINE_SERVE_GATEWAY` is false or absent, and
///   `MEIVA_GATEWAY_URL` is configured): the machine does not run a local gate;
///   its cluster lives at `MEIVA_GATEWAY_URL` (e.g. `http://10.0.0.5:18280`).
///   The entry is the same origin (a legacy `:8000` gateway maps to the `:3000`
///   console), and the gateway URL is `MEIVA_GATEWAY_URL`.
pub fn endpoints_from_env_text(text: &str) -> Option<Endpoints> {
    use crate::autologin::parse_env_value;

    let serve_gateway = parse_env_value(text, "MEIVA_MACHINE_SERVE_GATEWAY")
        .is_some_and(|v| matches!(v.to_ascii_lowercase().as_str(), "true" | "1" | "yes"));
    let gateway_port =
        parse_env_value(text, "MEIVA_GATEWAY_PORT").and_then(|v| v.parse::<u16>().ok());

    if serve_gateway {
        let entry = parse_env_value(text, "MEIVA_FRONTEND_HEALTHCHECK_URL")
            .and_then(|v| parse_entry(&v))
            .unwrap_or_else(|| {
                parse_entry("http://localhost:18280").expect("default loopback entry URL")
            });
        let gateway = derive_gateway_with_port(&entry, gateway_port.or(entry.port()));
        return Some(Endpoints { entry, gateway });
    }

    let mut gateway = parse_env_value(text, "MEIVA_GATEWAY_URL").and_then(|v| parse_entry(&v))?;
    gateway.set_path("");
    gateway.set_query(None);
    gateway.set_fragment(None);
    let entry = derive_entry_from_gateway(&gateway);
    Some(Endpoints { entry, gateway })
}

/// Resolve the configured settings into a usable endpoint pair, or `None` when
/// no server address has been configured yet (Android before onboarding).
pub fn resolve(settings: &Settings) -> Option<Endpoints> {
    let entry = parse_entry(settings.entry_url.as_deref()?)?;
    let gateway = settings
        .gateway_url
        .as_deref()
        .and_then(parse_entry)
        .unwrap_or_else(|| derive_gateway(&entry));
    Some(Endpoints { entry, gateway })
}

/// Resolve endpoints and, when requested by the platform, reject persisted
/// public cleartext targets too. Validation at save time protects the normal UI
/// path; this second boundary covers hand-edited or legacy `settings.json`.
pub fn resolve_checked(settings: &Settings, private_cleartext_only: bool) -> Option<Endpoints> {
    let endpoints = resolve(settings)?;
    if private_cleartext_only
        && (!is_private_host(&endpoints.entry) || !is_private_host(&endpoints.gateway))
    {
        return None;
    }
    Some(endpoints)
}

/// Whether a cleartext URL points somewhere it is safe to send a session
/// cookie: RFC1918, CGNAT/VPN-overlay (100.64.0.0/10), link-local, or loopback.
///
/// This is the policy Android's network security config is meant to carry but
/// cannot — `<domain>` takes a hostname or an IP literal, never a prefix — so
/// the app enforces it on the one cleartext origin it ever loads. `https`
/// URLs are exempt: TLS is the protection this stands in for.
///
/// A host that does not resolve is refused rather than assumed private: the
/// safe default for "cannot tell" is no.
// Called only from the Android build, but compiled and unit-tested on every
// host — the range arithmetic is exactly the part worth testing where the
// tests actually run.
#[cfg_attr(not(target_os = "android"), allow(dead_code))]
pub fn is_private_host(url: &Url) -> bool {
    use std::net::IpAddr;

    if url.scheme() == "https" {
        return true;
    }
    let Some(host) = url.host_str() else {
        return false;
    };
    let port = url.port_or_known_default().unwrap_or(80);
    let Ok(addresses) = (host, port).to_socket_addrs() else {
        return false;
    };
    let mut any = false;
    for address in addresses {
        any = true;
        let private = match address.ip() {
            IpAddr::V4(v4) => {
                v4.is_loopback()
                    || v4.is_private()
                    || v4.is_link_local()
                    // 100.64.0.0/10 — carrier-grade NAT, which is also the
                    // range some VPN overlays hand out to their nodes.
                    || (v4.octets()[0] == 100 && (64..128).contains(&v4.octets()[1]))
            }
            // Loopback, link-local (fe80::/10) and unique-local (fc00::/7).
            IpAddr::V6(v6) => {
                v6.is_loopback()
                    || (v6.segments()[0] & 0xffc0) == 0xfe80
                    || (v6.segments()[0] & 0xfe00) == 0xfc00
            }
        };
        // Every resolved address must be private: a name that also resolves to
        // a public address is a name that can send the cookie into the open.
        if !private {
            return false;
        }
    }
    any
}

/// Whether a same-window navigation is allowed to proceed.
///
/// HTTP(S) only, and the origin must be one of the configured endpoints.
/// Everything else is
/// cancelled and handed to the external opener. The app's own bundled pages
/// (onboarding, the unreachable screen) are served over the Tauri custom
/// protocol and are always allowed — they are the binary's own assets.
pub fn is_allowed_nav(url: &Url, endpoints: Option<&Endpoints>) -> bool {
    if is_app_asset(url) {
        return true;
    }
    if !matches!(url.scheme(), "http" | "https") {
        return false;
    }
    let Some(endpoints) = endpoints else {
        return false;
    };
    let origin = url.origin();
    origin == endpoints.entry.origin() || origin == endpoints.gateway.origin()
}

/// The app's own bundled assets, whose origin differs per platform
/// (`tauri://localhost` on macOS/Linux, `http://tauri.localhost` on Android).
fn is_app_asset(url: &Url) -> bool {
    match url.scheme() {
        "tauri" | "asset" | "ipc" => true,
        "http" | "https" => matches!(url.host_str(), Some("tauri.localhost")),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn url(raw: &str) -> Url {
        Url::parse(raw).expect("test url")
    }

    #[test]
    fn bare_host_becomes_the_gate_url() {
        assert_eq!(
            parse_entry("box.local").map(|u| u.to_string()),
            Some("http://box.local:18280/".to_string())
        );
    }

    #[test]
    fn host_with_port_is_respected() {
        assert_eq!(
            parse_entry("10.0.0.3:3100").map(|u| u.to_string()),
            Some("http://10.0.0.3:3100/".to_string())
        );
    }

    #[test]
    fn full_url_passes_through() {
        assert_eq!(
            parse_entry("https://meiva.example.com/").map(|u| u.to_string()),
            Some("https://meiva.example.com/".to_string())
        );
    }

    #[test]
    fn server_address_normalization_uses_the_single_origin_port() {
        assert_eq!(
            normalize_entry_address("10.0.0.72"),
            Ok("http://10.0.0.72:18280/".to_string())
        );
        assert_eq!(
            normalize_entry_address("http://box.local:18280"),
            Ok("http://box.local:18280/".to_string())
        );
        assert_eq!(
            normalize_entry_address("https://meiva.example.com/login"),
            Ok("https://meiva.example.com/".to_string())
        );
    }

    #[test]
    fn server_address_normalization_keeps_custom_ports_and_strips_routes() {
        assert_eq!(
            normalize_entry_address("http://box.local:3100"),
            Ok("http://box.local:3100/".to_string())
        );
        assert_eq!(
            normalize_entry_address("http://box.local:8000/login?next=%2F#top"),
            Ok("http://box.local:8000/".to_string())
        );
        assert!(normalize_entry_address("ftp://box.local").is_err());
    }

    #[test]
    fn gateway_override_normalization_mirrors_the_entry_rules() {
        assert_eq!(
            normalize_gateway_address("box.local"),
            Ok("http://box.local:18280/".to_string())
        );
        assert_eq!(
            normalize_gateway_address("https://box.local:3100/api"),
            Ok("https://box.local:3100/".to_string())
        );
        assert_eq!(
            normalize_gateway_address("https://box.local:8000/pages/home"),
            Ok("https://box.local:8000/".to_string())
        );
    }

    #[test]
    fn non_http_schemes_are_rejected() {
        assert!(parse_entry("file:///etc/passwd").is_none());
        assert!(parse_entry("javascript:alert(1)").is_none());
        assert!(parse_entry("   ").is_none());
    }

    #[test]
    fn gateway_is_the_entry_origin() {
        let entry = url("http://10.0.0.3:18280/some/path");
        assert_eq!(derive_gateway(&entry).to_string(), "http://10.0.0.3:18280/");
        let public = url("https://meiva.example.com/login");
        assert_eq!(
            derive_gateway(&public).to_string(),
            "https://meiva.example.com/"
        );
    }

    #[test]
    fn pinned_gateway_wins_over_derivation() {
        let settings = Settings {
            entry_url: Some("http://box:3000".into()),
            gateway_url: Some("http://other:9000".into()),
            ..Settings::default()
        };
        let resolved = resolve(&settings).expect("resolved");
        assert_eq!(resolved.gateway.to_string(), "http://other:9000/");
    }

    #[test]
    fn unconfigured_entry_resolves_to_nothing() {
        let settings = Settings {
            entry_url: None,
            ..Settings::default()
        };
        assert!(resolve(&settings).is_none());
    }

    #[test]
    fn checked_resolution_refuses_a_persisted_public_cleartext_target() {
        let settings = Settings {
            entry_url: Some("http://1.1.1.1:3000".into()),
            gateway_url: Some("http://1.1.1.1:8000".into()),
            ..Settings::default()
        };
        assert!(resolve_checked(&settings, true).is_none());
        assert!(resolve_checked(&settings, false).is_some());
    }

    #[test]
    fn navigation_allows_only_the_configured_origins() {
        let endpoints = resolve(&Settings {
            entry_url: Some("http://box:18280".into()),
            ..Settings::default()
        })
        .expect("resolved");
        assert!(is_allowed_nav(
            &url("http://box:18280/agents"),
            Some(&endpoints)
        ));
        assert!(is_allowed_nav(
            &url("http://box:18280/api/system"),
            Some(&endpoints)
        ));
        assert!(!is_allowed_nav(
            &url("http://box:8000/api/system"),
            Some(&endpoints)
        ));
    }

    #[test]
    fn navigation_rejects_everything_else() {
        let endpoints = resolve(&Settings {
            entry_url: Some("http://box:3000".into()),
            ..Settings::default()
        })
        .expect("resolved");
        assert!(!is_allowed_nav(
            &url("https://github.com/anthropics"),
            Some(&endpoints)
        ));
        assert!(!is_allowed_nav(
            &url("http://evil.example/"),
            Some(&endpoints)
        ));
        assert!(!is_allowed_nav(
            &url("http://box:3001/not-the-gate"),
            Some(&endpoints)
        ));
        assert!(!is_allowed_nav(
            &url("https://box:3000/scheme-changed"),
            Some(&endpoints)
        ));
        assert!(!is_allowed_nav(
            &url("http://localhost:9999/unconfigured"),
            Some(&endpoints)
        ));
        assert!(!is_allowed_nav(
            &url("file:///etc/passwd"),
            Some(&endpoints)
        ));
    }

    #[test]
    fn app_assets_are_allowed_even_before_onboarding() {
        assert!(is_allowed_nav(&url("tauri://localhost/index.html"), None));
        assert!(is_allowed_nav(
            &url("http://tauri.localhost/index.html"),
            None
        ));
        assert!(!is_allowed_nav(&url("https://github.com/"), None));
    }

    #[test]
    fn cleartext_is_confined_to_private_space() {
        // Loopback and RFC1918 literals are what a cluster actually lives on.
        assert!(is_private_host(&url("http://127.0.0.1:3000/")));
        assert!(is_private_host(&url("http://192.168.1.10:3000/")));
        assert!(is_private_host(&url("http://10.1.2.3:3000/")));
        assert!(is_private_host(&url("http://172.16.0.9:3000/")));
        // 100.64.0.0/10 — the CGNAT / VPN-overlay range.
        assert!(is_private_host(&url("http://100.101.102.103:3000/"))); // tailnet-ip-ok: CGNAT in-range boundary fixture
    }

    #[test]
    fn cleartext_to_a_public_address_is_refused() {
        assert!(!is_private_host(&url("http://1.1.1.1:3000/")));
        // 100.128.x is just outside 100.64.0.0/10 and must not be mistaken
        // for it — the boundary is the whole point of the mask.
        assert!(!is_private_host(&url("http://100.128.0.1:3000/")));
        assert!(!is_private_host(&url("http://172.32.0.1:3000/")));
    }

    #[test]
    fn tls_is_exempt_from_the_range_policy() {
        assert!(is_private_host(&url("https://meiva.example.com/")));
    }

    #[test]
    fn an_unresolvable_host_is_refused_rather_than_assumed_private() {
        assert!(!is_private_host(&url("http://no-such-host.invalid:3000/")));
    }

    #[test]
    fn gateway_host_env_defaults_to_the_single_origin() {
        let env = "MEIVA_MACHINE_SERVE_GATEWAY=true\n";
        let resolved = endpoints_from_env_text(env).expect("gateway host endpoints");
        assert_eq!(resolved.entry.to_string(), "http://localhost:18280/");
        assert_eq!(resolved.gateway.to_string(), "http://localhost:18280/");
    }

    #[test]
    fn gateway_host_env_keeps_a_pinned_legacy_gateway_port() {
        let env = "\
MEIVA_GATEWAY_URL=http://10.0.0.46:8000
MEIVA_GATEWAY_PORT=8000
MEIVA_FRONTEND_HEALTHCHECK_URL=http://localhost:3000
MEIVA_MACHINE_SERVE_GATEWAY=true
";
        let resolved = endpoints_from_env_text(env).expect("gateway host endpoints");
        assert_eq!(resolved.entry.to_string(), "http://localhost:3000/");
        assert_eq!(resolved.gateway.to_string(), "http://localhost:8000/");
    }

    #[test]
    fn agent_runner_host_env_uses_the_single_origin_of_its_gateway() {
        let env = "\
MEIVA_GATEWAY_URL=http://10.0.0.46:18280
MEIVA_MACHINE_SERVE_GATEWAY='false'
";
        let resolved = endpoints_from_env_text(env).expect("agent-runner endpoints");
        assert_eq!(resolved.entry.to_string(), "http://10.0.0.46:18280/");
        assert_eq!(resolved.gateway.to_string(), "http://10.0.0.46:18280/");
    }

    #[test]
    fn agent_runner_host_env_maps_a_legacy_gateway_to_its_console() {
        let env = "\
MEIVA_GATEWAY_URL=http://10.0.0.46:8000
MEIVA_GATEWAY_PORT='8000'
MEIVA_FRONTEND_HEALTHCHECK_URL=http://localhost:3000
MEIVA_MACHINE_SERVE_GATEWAY='false'
";
        let resolved = endpoints_from_env_text(env).expect("agent-runner endpoints");
        assert_eq!(resolved.entry.to_string(), "http://10.0.0.46:3000/");
        assert_eq!(resolved.gateway.to_string(), "http://10.0.0.46:8000/");
    }

    #[test]
    fn empty_host_env_yields_no_discovered_endpoints() {
        assert!(endpoints_from_env_text("MEIVA_MACHINE_NAME=bare\n").is_none());
    }
}
