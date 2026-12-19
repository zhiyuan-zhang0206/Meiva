//! The desktop app's host origin and URL-normalization facts.
//!
//! The values and expected cases are generated from the host deploy owner by
//! `services/agent_runner/host_deploy/tests/test_app_origin_fixture.py`; the shared fixture is
//! embedded here so the app and the deploy owner cannot drift on the browser port or
//! normalization rules.

use std::sync::OnceLock;

use serde::Deserialize;

const FIXTURE: &str =
    include_str!("../../../../services/agent_runner/host_deploy/tests/fixtures/app_origins.json");

#[cfg(test)]
#[derive(Deserialize)]
pub(crate) struct NormalizeCase {
    pub(crate) name: String,
    pub(crate) input: String,
    pub(crate) expected: Option<String>,
    #[serde(default)]
    pub(crate) error: bool,
}

#[derive(Deserialize)]
pub(crate) struct AppOrigins {
    pub(crate) default_browser_port: u16,
    pub(crate) default_entry_url: String,
    pub(crate) public_origin: String,
    #[cfg(test)]
    pub(crate) normalize_cases: Vec<NormalizeCase>,
}

pub(crate) fn fixture() -> &'static AppOrigins {
    static FIXTURE_DATA: OnceLock<AppOrigins> = OnceLock::new();
    FIXTURE_DATA
        .get_or_init(|| serde_json::from_str(FIXTURE).expect("app_origins.json fixture must parse"))
}

pub(crate) fn default_browser_port() -> u16 {
    fixture().default_browser_port
}

pub(crate) fn default_entry_url() -> &'static str {
    &fixture().default_entry_url
}

pub(crate) fn public_origin() -> &'static str {
    &fixture().public_origin
}
