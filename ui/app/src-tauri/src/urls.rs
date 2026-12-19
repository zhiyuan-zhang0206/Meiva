//! Endpoint resolution and the same-window navigation allow list.
//!
//! One fact about the cluster shape drives everything here: the Agent Host browser
//! port is a **single origin** serving the console, the gateway API and SSE, so the
//! entry and the gateway are the same origin by default. The session cookie is
//! host-only, so an entry page and a gateway on different hosts leave the cookie on
//! the wrong host and login loops. A pinned gateway (advanced override) remains
//! supported.
//!
//! Same-window navigation is confined to the entry and gateway origins.

use std::net::ToSocketAddrs;

use tauri::Url;

use crate::app_origins::default_browser_port;
use crate::settings::Settings;

/// The pair of URLs the app talks to.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Endpoints {
    /// The entry — what the main window loads.
    pub entry: Url,
    /// The gateway — what the injected scripts call for auth and SSE.
    pub gateway: Url,
}

/// One server-address normalization used by saving and resolving on both platforms.
///
/// A bare host or `http` URL without a port gets the host deploy owner's browser port; an
/// `https` URL without a port keeps the scheme default; any explicit port is kept as entered.
/// Onboarding stores origins, not deep links, so credentials, paths, queries and fragments are
/// dropped.
pub(crate) fn normalize_server_address(raw: &str) -> Result<Url, String> {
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
        url.set_port(Some(default_browser_port()))
            .expect("HTTP(S) URLs with a host can carry a port");
    }

    url.set_username("")
        .expect("HTTP(S) URLs with a host can remove a username");
    url.set_password(None)
        .expect("HTTP(S) URLs with a host can remove a password");
    url.set_path("");
    url.set_query(None);
    url.set_fragment(None);
    Ok(url)
}

/// Parse a user-supplied server address through the one normalization rule.
pub fn parse_entry(raw: &str) -> Option<Url> {
    normalize_server_address(raw).ok()
}

/// The gateway that goes with an entry URL: the entry's own origin.
pub fn derive_gateway(entry: &Url) -> Url {
    let mut gateway = entry.clone();
    gateway.set_path("");
    gateway.set_query(None);
    gateway.set_fragment(None);
    gateway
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
            Some("http://box.local:8280/".to_string())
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
    fn normalization_matches_the_shared_host_cases() {
        for case in &crate::app_origins::fixture().normalize_cases {
            let result = normalize_server_address(&case.input);
            if case.error {
                assert!(
                    result.is_err(),
                    "{}: expected an error, got {result:?}",
                    case.name
                );
            } else {
                let expected = case.expected.as_deref().expect("expected normalized URL");
                let actual = result.unwrap_or_else(|err| panic!("{}: {err}", case.name));
                assert_eq!(actual.to_string(), expected, "{}", case.name);
            }
        }
    }

    #[test]
    fn server_address_normalization_keeps_custom_ports_and_strips_routes() {
        assert_eq!(
            normalize_server_address("http://box.local:3100").map(|url| url.to_string()),
            Ok("http://box.local:3100/".to_string())
        );
        assert_eq!(
            normalize_server_address("http://box.local:8443/login?next=%2F#top")
                .map(|url| url.to_string()),
            Ok("http://box.local:8443/".to_string())
        );
        assert!(normalize_server_address("ftp://box.local").is_err());
    }

    #[test]
    fn non_http_schemes_are_rejected() {
        assert!(parse_entry("file:///etc/passwd").is_none());
        assert!(parse_entry("javascript:alert(1)").is_none());
        assert!(parse_entry("   ").is_none());
    }

    #[test]
    fn gateway_is_the_entry_origin() {
        let entry = url("http://10.0.0.3:8280/some/path");
        assert_eq!(derive_gateway(&entry).to_string(), "http://10.0.0.3:8280/");
        let public = url("https://meiva.example.com/login");
        assert_eq!(
            derive_gateway(&public).to_string(),
            "https://meiva.example.com/"
        );
    }

    #[test]
    fn pinned_gateway_wins_over_derivation() {
        let settings = Settings {
            entry_url: Some("http://box:8280".into()),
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
            entry_url: Some("http://1.1.1.1:8280".into()),
            gateway_url: Some("http://1.1.1.1:9000".into()),
            ..Settings::default()
        };
        assert!(resolve_checked(&settings, true).is_none());
        assert!(resolve_checked(&settings, false).is_some());
    }

    #[test]
    fn navigation_allows_only_the_configured_origins() {
        let endpoints = resolve(&Settings {
            entry_url: Some("http://box:8280".into()),
            ..Settings::default()
        })
        .expect("resolved");
        assert!(is_allowed_nav(
            &url("http://box:8280/agents"),
            Some(&endpoints)
        ));
        assert!(is_allowed_nav(
            &url("http://box:8280/api/system"),
            Some(&endpoints)
        ));
        assert!(!is_allowed_nav(
            &url("http://box:8281/api/system"),
            Some(&endpoints)
        ));
    }

    #[test]
    fn navigation_rejects_everything_else() {
        let endpoints = resolve(&Settings {
            entry_url: Some("http://box:8280".into()),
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
            &url("http://box:8281/not-the-gate"),
            Some(&endpoints)
        ));
        assert!(!is_allowed_nav(
            &url("https://box:8280/scheme-changed"),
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
        assert!(is_private_host(&url("http://127.0.0.1:8280/")));
        assert!(is_private_host(&url("http://192.168.1.10:8280/")));
        assert!(is_private_host(&url("http://10.1.2.3:8280/")));
        assert!(is_private_host(&url("http://172.16.0.9:8280/")));
        // 100.64.0.0/10 — the CGNAT / VPN-overlay range.
        assert!(is_private_host(&url("http://100.101.102.103:8280/"))); // tailnet-ip-ok: CGNAT in-range boundary fixture
    }

    #[test]
    fn cleartext_to_a_public_address_is_refused() {
        assert!(!is_private_host(&url("http://1.1.1.1:8280/")));
        // 100.128.x is just outside 100.64.0.0/10 and must not be mistaken
        // for it — the boundary is the whole point of the mask.
        assert!(!is_private_host(&url("http://100.128.0.1:8280/")));
        assert!(!is_private_host(&url("http://172.32.0.1:8280/")));
    }

    #[test]
    fn tls_is_exempt_from_the_range_policy() {
        assert!(is_private_host(&url("https://meiva.example.com/")));
    }

    #[test]
    fn an_unresolvable_host_is_refused_rather_than_assumed_private() {
        assert!(!is_private_host(&url("http://no-such-host.invalid:8280/")));
    }
}
