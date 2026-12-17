//! App settings — `settings.json` in the platform config directory.
//!
//! The file carries the connection keys (`entryUrl`, `gatewayUrl`, `autoLogin`)
//! plus the notification consent switch (`notifications`). Android credentials
//! deliberately live outside this file in Keystore. Every key is optional: a
//! missing or unparseable file falls back to [`Settings::default`] rather than
//! failing the launch — an app that cannot start is worse than an app on
//! defaults.

use std::fs;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

/// Desktop entry default — the always-up gate, which serves the login page when
/// signed out and proxies the console when signed in. Android has no default:
/// a phone is never the machine the cluster runs on, so it must be told.
#[cfg(not(target_os = "android"))]
pub const DEFAULT_ENTRY_URL: &str = "http://127.0.0.1:18280";

/// File name inside the app config directory.
const FILE_NAME: &str = "settings.json";

/// Persisted app configuration.
///
/// `entry_url` is `None` on Android until first-run onboarding stores one; on
/// desktop it defaults to the local gate. `gateway_url` is `None` unless the
/// user pins it — otherwise it is derived from the entry URL the same way the
/// web console derives `API_BASE` (same host, gateway port).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct Settings {
    pub entry_url: Option<String>,
    pub gateway_url: Option<String>,
    /// Tailscale host (bare host or URL) tried after the local origin and before
    /// the public domain; see `endpoint_candidates`.
    pub tailscale_host: Option<String>,
    /// Desktop only: log in with the local cluster secret when one exists.
    /// Android starts from its Keystore-held secret instead.
    pub auto_login: bool,
    /// Raise local notifications for the events the gateway's notification
    /// spine decides to deliver. Android and macOS both render them.
    pub notifications: bool,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            // Android has no meaningful default server — the first run asks.
            #[cfg(target_os = "android")]
            entry_url: None,
            #[cfg(not(target_os = "android"))]
            entry_url: Some(DEFAULT_ENTRY_URL.to_string()),
            gateway_url: None,
            tailscale_host: None,
            auto_login: true,
            // Notifications are opt-in on onboarding; do not raise Android's
            // permission prompt before the user has seen the switch that
            // explains it.
            notifications: false,
        }
    }
}

impl Settings {
    /// Load `settings.json` from `dir`, falling back to defaults when the file
    /// is missing or malformed.
    pub fn load(dir: &Path) -> Self {
        let path = dir.join(FILE_NAME);
        let Ok(text) = fs::read_to_string(&path) else {
            return Self::default();
        };
        match serde_json::from_str(&text) {
            Ok(settings) => settings,
            Err(err) => {
                log::warn!("settings.json is not valid JSON ({err}); using defaults");
                Self::default()
            }
        }
    }

    /// Write `settings.json` into `dir`, creating the directory if needed.
    pub fn save(&self, dir: &Path) -> Result<(), String> {
        fs::create_dir_all(dir).map_err(|e| format!("cannot create {}: {e}", dir.display()))?;
        let path = dir.join(FILE_NAME);
        let text = serde_json::to_string_pretty(self).map_err(|e| e.to_string())?;
        fs::write(&path, text).map_err(|e| format!("cannot write {}: {e}", path.display()))
    }

    /// Apply endpoints discovered from the desktop host's `$MEIVA_HOME/.env` when
    /// settings have not been customized away from the default loopback gate.
    ///
    /// On a gateway host (`MEIVA_MACHINE_SERVE_GATEWAY=true`), this picks up
    /// local worktree port overrides (`MEIVA_FRONTEND_HEALTHCHECK_URL`,
    /// `MEIVA_GATEWAY_PORT`). On an agent-runner host
    /// (`MEIVA_MACHINE_SERVE_GATEWAY=false`), this replaces the default
    /// the default loopback origin with the cluster's remote gate and gateway derived from
    /// `MEIVA_GATEWAY_URL`.
    #[cfg(any(desktop, test))]
    pub fn apply_env_endpoints(&mut self, discovered: Option<&crate::urls::Endpoints>) {
        let Some(endpoints) = discovered else {
            return;
        };
        if self.gateway_url.is_some() || !is_default_loopback_entry(self.entry_url.as_deref()) {
            return;
        }
        self.entry_url = Some(endpoints.entry.to_string());
        if endpoints.gateway != crate::urls::derive_gateway(&endpoints.entry) {
            self.gateway_url = Some(endpoints.gateway.to_string());
        }
    }
}

#[cfg(any(desktop, test))]
fn is_default_loopback_entry(raw: Option<&str>) -> bool {
    let Some(raw) = raw else {
        return true;
    };
    matches!(
        raw.trim().trim_end_matches('/'),
        "" | "http://localhost:18280"
            | "http://127.0.0.1:18280"
            | "http://localhost:3000"
            | "http://127.0.0.1:3000"
    )
}

/// Where `settings.json` lives. Resolved from the Tauri path API so each
/// platform lands in its own convention (`~/Library/Application Support/…`,
/// `%APPDATA%\…`, the Android app data dir).
pub fn config_dir<R: tauri::Runtime>(app: &tauri::AppHandle<R>) -> PathBuf {
    use tauri::Manager;
    app.path()
        .app_config_dir()
        .expect("the platform must expose an app config directory")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_file_yields_defaults() {
        let dir = std::env::temp_dir().join("meiva-app-settings-missing");
        let _ = fs::remove_dir_all(&dir);
        assert_eq!(Settings::load(&dir), Settings::default());
    }

    #[test]
    fn mobile_features_are_opt_in_by_default() {
        let settings = Settings::default();
        assert!(!settings.notifications);
    }

    #[test]
    fn round_trips_through_disk() {
        let dir = std::env::temp_dir().join("meiva-app-settings-roundtrip");
        let _ = fs::remove_dir_all(&dir);
        let settings = Settings {
            entry_url: Some("http://box:3000".into()),
            gateway_url: Some("http://box:8123".into()),
            tailscale_host: Some("box.tail1234.ts.net".into()),
            auto_login: false,
            notifications: false,
        };
        settings.save(&dir).expect("save");
        assert_eq!(Settings::load(&dir), settings);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn partial_json_keeps_defaults_for_absent_keys() {
        let dir = std::env::temp_dir().join("meiva-app-settings-partial");
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("mkdir");
        fs::write(
            dir.join(FILE_NAME),
            r#"{"autoLogin": false, "backgroundService": true}"#,
        )
        .expect("write");
        let loaded = Settings::load(&dir);
        assert!(!loaded.auto_login);
        assert_eq!(loaded.gateway_url, Settings::default().gateway_url);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn malformed_json_falls_back_instead_of_panicking() {
        let dir = std::env::temp_dir().join("meiva-app-settings-malformed");
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("mkdir");
        fs::write(dir.join(FILE_NAME), "{ not json").expect("write");
        assert_eq!(Settings::load(&dir), Settings::default());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn default_loopback_settings_adopt_discovered_runner_endpoints() {
        let mut settings = Settings::default();
        let discovered = crate::urls::endpoints_from_env_text(
            "MEIVA_MACHINE_SERVE_GATEWAY=false\nMEIVA_GATEWAY_URL=http://10.0.0.46:18280\n",
        );
        settings.apply_env_endpoints(discovered.as_ref());
        assert_eq!(
            settings.entry_url.as_deref(),
            Some("http://10.0.0.46:18280/")
        );
        assert_eq!(settings.gateway_url, None);
    }

    #[test]
    fn default_loopback_settings_record_custom_gateway_port_from_env() {
        let mut settings = Settings::default();
        let discovered = crate::urls::endpoints_from_env_text(
            "MEIVA_MACHINE_SERVE_GATEWAY=true\nMEIVA_FRONTEND_HEALTHCHECK_URL=http://localhost:3100\nMEIVA_GATEWAY_PORT=8100\n",
        );
        settings.apply_env_endpoints(discovered.as_ref());
        assert_eq!(
            settings.entry_url.as_deref(),
            Some("http://localhost:3100/")
        );
        assert_eq!(
            settings.gateway_url.as_deref(),
            Some("http://localhost:8100/")
        );
    }

    #[test]
    fn explicit_custom_entry_url_is_not_overwritten_by_env_discovery() {
        let mut settings = Settings {
            entry_url: Some("https://meiva.example.com".into()),
            gateway_url: None,
            ..Settings::default()
        };
        let discovered = crate::urls::endpoints_from_env_text(
            "MEIVA_MACHINE_SERVE_GATEWAY=false\nMEIVA_GATEWAY_URL=http://10.0.0.46:8000\n",
        );
        settings.apply_env_endpoints(discovered.as_ref());
        assert_eq!(
            settings.entry_url.as_deref(),
            Some("https://meiva.example.com")
        );
    }
}
