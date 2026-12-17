//! Ordered fallback candidates for the single-origin front door.
//!
//! The same cluster is reachable on up to three routes, tried in this order:
//! the local loopback origin (desktop only), the user's Tailscale host on the
//! single-origin port, then the public HTTPS domain. The first candidate that
//! answers its probe wins; the order is the preference, so a healthy local origin
//! is never bypassed by a slower route.

use std::time::Duration;

use tauri::Url;

use crate::settings::Settings;
use crate::urls::{is_private_host, parse_entry, Endpoints, SINGLE_ORIGIN_PORT};

/// Public HTTPS front door of the cluster.
pub const PUBLIC_ORIGIN: &str = "https://meiva.zhiyuanzhang02.com";

/// Per-candidate probe budget; a dead route must not stall the launch.
pub const PROBE_TIMEOUT: Duration = Duration::from_millis(1500);

/// The candidate origins for `settings`, most preferred first, without duplicates.
///
/// Loopback is only a candidate where the cluster can run locally (`desktop`).
/// The Tailscale route comes from `tailscale_host`, falling back to a configured
/// non-loopback `entry_url`.
pub fn ordered_candidates(settings: &Settings, desktop: bool) -> Vec<Url> {
    let mut candidates: Vec<Url> = Vec::new();
    let mut push = |url: Option<Url>| {
        if let Some(url) = url {
            if !candidates.iter().any(|seen| seen.origin() == url.origin()) {
                candidates.push(url);
            }
        }
    };
    if desktop {
        push(parse_entry(&format!(
            "http://127.0.0.1:{SINGLE_ORIGIN_PORT}"
        )));
    }
    let configured = settings
        .tailscale_host
        .as_deref()
        .and_then(parse_entry)
        .or_else(|| {
            settings
                .entry_url
                .as_deref()
                .and_then(parse_entry)
                .filter(|url| !is_loopback(url) && url.origin() != public_origin().origin())
        });
    push(configured);
    push(Some(public_origin()));
    candidates
}

/// The endpoints to fail over to when `primary` stopped answering: the first
/// candidate (other than the primary's own origin) whose probe succeeds, as a
/// single-origin pair. With `private_cleartext_only` (Android) a cleartext
/// candidate outside private space is never tried; `https` is exempt.
pub fn failover_endpoints(
    settings: &Settings,
    primary: &Url,
    desktop: bool,
    private_cleartext_only: bool,
    probe: impl Fn(&Url) -> bool,
) -> Option<Endpoints> {
    let candidates: Vec<Url> = ordered_candidates(settings, desktop)
        .into_iter()
        .filter(|url| url.origin() != primary.origin())
        .filter(|url| !private_cleartext_only || is_private_host(url))
        .collect();
    select_reachable(&candidates, probe).map(|entry| Endpoints {
        gateway: entry.clone(),
        entry,
    })
}

/// The first candidate for which `probe` returns true, in order.
pub fn select_reachable(candidates: &[Url], probe: impl Fn(&Url) -> bool) -> Option<Url> {
    candidates.iter().find(|url| probe(url)).cloned()
}

/// Probe by fetching `/healthz`; any 2xx means the origin is serving.
pub fn probe_healthz(origin: &Url) -> bool {
    let Ok(health) = origin.join("/healthz") else {
        return false;
    };
    reqwest::blocking::Client::builder()
        .timeout(PROBE_TIMEOUT)
        .build()
        .and_then(|client| client.get(health).send())
        .is_ok_and(|response| response.status().is_success())
}

fn public_origin() -> Url {
    Url::parse(PUBLIC_ORIGIN).expect("public origin constant is a URL")
}

fn is_loopback(url: &Url) -> bool {
    matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn strings(urls: &[Url]) -> Vec<String> {
        urls.iter().map(Url::to_string).collect()
    }

    fn with_tailscale(host: &str) -> Settings {
        Settings {
            tailscale_host: Some(host.into()),
            ..Settings::default()
        }
    }

    #[test]
    fn desktop_order_is_loopback_then_tailscale_then_public() {
        let got = ordered_candidates(&with_tailscale("box.tail1234.ts.net"), true);
        assert_eq!(
            strings(&got),
            vec![
                "http://127.0.0.1:18280/",
                "http://box.tail1234.ts.net:18280/",
                "https://meiva.zhiyuanzhang02.com/",
            ]
        );
    }

    #[test]
    fn mobile_skips_loopback() {
        let got = ordered_candidates(&with_tailscale("box.tail1234.ts.net"), false);
        assert_eq!(
            strings(&got),
            vec![
                "http://box.tail1234.ts.net:18280/",
                "https://meiva.zhiyuanzhang02.com/",
            ]
        );
    }

    #[test]
    fn unconfigured_desktop_falls_back_to_loopback_then_public() {
        let got = ordered_candidates(&Settings::default(), true);
        assert_eq!(
            strings(&got),
            vec![
                "http://127.0.0.1:18280/",
                "https://meiva.zhiyuanzhang02.com/"
            ]
        );
    }

    #[test]
    fn a_configured_remote_entry_stands_in_for_the_tailscale_host() {
        let settings = Settings {
            entry_url: Some("http://10.0.0.9:18280".into()),
            ..Settings::default()
        };
        assert_eq!(
            strings(&ordered_candidates(&settings, false)),
            vec![
                "http://10.0.0.9:18280/",
                "https://meiva.zhiyuanzhang02.com/"
            ]
        );
    }

    #[test]
    fn duplicate_origins_collapse() {
        let settings = Settings {
            tailscale_host: Some("127.0.0.1".into()),
            ..Settings::default()
        };
        let got = ordered_candidates(&settings, true);
        assert_eq!(got.len(), 2);
        let public = Settings {
            entry_url: Some(PUBLIC_ORIGIN.into()),
            ..Settings::default()
        };
        assert_eq!(ordered_candidates(&public, false).len(), 1);
    }

    #[test]
    fn selection_takes_the_first_reachable_candidate_in_order() {
        let candidates = ordered_candidates(&with_tailscale("box.tail1234.ts.net"), true);
        let tailscale_and_public = |url: &Url| url.host_str() != Some("127.0.0.1");
        assert_eq!(
            select_reachable(&candidates, tailscale_and_public).map(|u| u.to_string()),
            Some("http://box.tail1234.ts.net:18280/".to_string())
        );
        let only_public = |url: &Url| url.scheme() == "https";
        assert_eq!(
            select_reachable(&candidates, only_public).map(|u| u.to_string()),
            Some("https://meiva.zhiyuanzhang02.com/".to_string())
        );
        assert_eq!(select_reachable(&candidates, |_| false), None);
        assert_eq!(
            select_reachable(&candidates, |_| true).map(|u| u.to_string()),
            Some("http://127.0.0.1:18280/".to_string())
        );
    }

    #[test]
    fn failover_skips_the_primary_and_adopts_the_first_reachable_candidate() {
        let settings = with_tailscale("10.0.0.9");
        let primary = Url::parse("http://127.0.0.1:18280/").expect("url");
        let down_local = |url: &Url| url.host_str() != Some("127.0.0.1");
        let got =
            failover_endpoints(&settings, &primary, true, false, down_local).expect("failover");
        assert_eq!(got.entry.to_string(), "http://10.0.0.9:18280/");
        assert_eq!(got.gateway, got.entry);
    }

    #[test]
    fn failover_never_reprobes_the_primary_and_falls_through_to_public() {
        let settings = with_tailscale("10.0.0.9");
        let primary = Url::parse("http://10.0.0.9:18280/").expect("url");
        let only_public_or_primary = |url: &Url| {
            assert_ne!(url.origin(), primary.origin(), "primary must not be probed");
            url.scheme() == "https"
        };
        let got = failover_endpoints(&settings, &primary, true, false, only_public_or_primary)
            .expect("failover");
        assert_eq!(got.entry.to_string(), "https://meiva.zhiyuanzhang02.com/");
    }

    #[test]
    fn failover_reports_nothing_when_every_route_is_down() {
        let primary = Url::parse("http://127.0.0.1:18280/").expect("url");
        assert!(
            failover_endpoints(&Settings::default(), &primary, true, false, |_| false).is_none()
        );
    }

    #[test]
    fn private_only_platforms_skip_public_cleartext_candidates() {
        let settings = with_tailscale("1.1.1.1");
        let primary = Url::parse("http://10.0.0.1:18280/").expect("url");
        let seen = std::cell::RefCell::new(Vec::new());
        let _ = failover_endpoints(&settings, &primary, false, true, |url| {
            seen.borrow_mut().push(url.to_string());
            false
        });
        assert_eq!(seen.into_inner(), vec!["https://meiva.zhiyuanzhang02.com/"]);
    }

    #[test]
    fn an_unreachable_origin_fails_its_probe() {
        let closed = Url::parse("http://127.0.0.1:1/").expect("url");
        assert!(!probe_healthz(&closed));
    }
}
