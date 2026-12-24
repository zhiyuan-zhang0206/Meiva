//! The fallback routes to a host.
//!
//! When the configured address stops answering, the app tries the local loopback origin (desktop
//! only), then the user's backup addresses in their order. The first one that answers its probe
//! wins. The app has no built-in remote address.

use std::time::Duration;

use reqwest::redirect::Policy;
use tauri::Url;

use crate::app_origins::default_entry_url;
use crate::settings::Settings;
use crate::urls::parse_entry;

/// Per-candidate probe budget; a dead route must not stall the launch.
pub const PROBE_TIMEOUT: Duration = Duration::from_millis(1500);

/// The origins to try when `primary` stopped answering, most preferred first, without duplicates
/// and without the primary's own origin.
///
/// Loopback is only a candidate where a host can run locally (`desktop`).
pub fn fallback_candidates(settings: &Settings, primary: &Url, desktop: bool) -> Vec<Url> {
    let local = desktop.then(default_entry_url);
    let mut candidates: Vec<Url> = Vec::new();
    for url in local
        .into_iter()
        .chain(settings.backup_urls.iter().map(String::as_str))
        .filter_map(parse_entry)
    {
        if url.origin() != primary.origin()
            && candidates.iter().all(|seen| seen.origin() != url.origin())
        {
            candidates.push(url);
        }
    }
    candidates
}

/// The first candidate for which `probe` returns true, in order.
pub fn select_reachable(candidates: &[Url], probe: impl Fn(&Url) -> bool) -> Option<Url> {
    candidates.iter().find(|url| probe(url)).cloned()
}

/// Probe by fetching the console's `/login`, which needs no session; only a 2xx from the origin
/// itself means it is serving. A redirect leads somewhere else, such as an access proxy's own
/// sign-in page.
pub fn probe_login_page(origin: &Url) -> bool {
    let Ok(page) = origin.join("/login") else {
        return false;
    };
    reqwest::blocking::Client::builder()
        .timeout(PROBE_TIMEOUT)
        .redirect(Policy::none())
        .build()
        .and_then(|client| client.get(page).send())
        .is_ok_and(|response| response.status().is_success())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fallbacks(primary: &str, backups: &[&str], desktop: bool) -> Vec<String> {
        let settings = Settings {
            backup_urls: backups.iter().map(ToString::to_string).collect(),
            ..Settings::default()
        };
        let primary = Url::parse(primary).expect("url");
        fallback_candidates(&settings, &primary, desktop)
            .iter()
            .map(Url::to_string)
            .collect()
    }

    #[test]
    fn desktop_tries_loopback_then_the_backups_in_order() {
        assert_eq!(
            fallbacks(
                "http://10.0.0.9:8290/",
                &["https://meiva.example.com", "box.local"],
                true
            ),
            [
                "http://127.0.0.1:8290/",
                "https://meiva.example.com/",
                "http://box.local:8290/",
            ]
        );
    }

    #[test]
    fn mobile_skips_loopback() {
        assert_eq!(
            fallbacks("http://10.0.0.9:8290/", &["box.local"], false),
            ["http://box.local:8290/"]
        );
    }

    #[test]
    fn the_primary_and_duplicates_are_left_out() {
        assert_eq!(
            fallbacks(
                "http://10.0.0.9:8290/",
                &[
                    "10.0.0.9",
                    "127.0.0.1",
                    "box.local",
                    "http://box.local:8290"
                ],
                true
            ),
            ["http://127.0.0.1:8290/", "http://box.local:8290/"]
        );
    }

    #[test]
    fn selection_takes_the_first_reachable_candidate_in_order() {
        let candidates = ["http://a.test/", "http://b.test/", "http://c.test/"]
            .map(|raw| Url::parse(raw).expect("url"));
        let select = |up: &[&str]| {
            select_reachable(&candidates, |url| {
                up.contains(&url.host_str().unwrap_or_default())
            })
            .map(|url| url.to_string())
        };
        assert_eq!(
            select(&["b.test", "c.test"]).as_deref(),
            Some("http://b.test/")
        );
        assert_eq!(select(&[]), None);
    }
}
