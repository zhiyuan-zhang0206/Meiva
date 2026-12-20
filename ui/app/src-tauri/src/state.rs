//! App state shared between the Tauri commands and the window plumbing.

use std::path::PathBuf;
use std::sync::Mutex;

use crate::settings::Settings;
use crate::urls::{self, Endpoints};

/// Persisted settings and the browser endpoint chosen for this session.
pub struct AppState {
    config_dir: PathBuf,
    settings: Mutex<Settings>,
    /// Session-only endpoints adopted when the configured ones stopped answering;
    /// never persisted, dropped as soon as the settings change.
    failover: Mutex<Option<Endpoints>>,
}

impl AppState {
    pub fn new(config_dir: PathBuf, settings: Settings) -> Self {
        Self {
            config_dir,
            settings: Mutex::new(settings),
            failover: Mutex::new(None),
        }
    }

    pub fn settings(&self) -> Settings {
        self.settings.lock().expect("settings lock").clone()
    }

    /// Resolved browser endpoint, or `None` when no server has been configured
    /// (Android before onboarding).
    pub fn endpoints(&self) -> Option<Endpoints> {
        if let Some(adopted) = self.failover.lock().expect("failover lock").clone() {
            return Some(adopted);
        }
        urls::resolve_checked(&self.settings(), cfg!(target_os = "android"))
    }

    /// Replace the settings and persist them. The caller decides what to do
    /// with the window afterwards (usually navigate to the new entry URL).
    pub fn update(&self, next: Settings) -> Result<(), String> {
        next.save(&self.config_dir)?;
        *self.settings.lock().expect("settings lock") = next;
        *self.failover.lock().expect("failover lock") = None;
        Ok(())
    }

    /// Serve `adopted` instead of the configured endpoints until the settings change.
    pub fn adopt_failover(&self, adopted: Endpoints) {
        *self.failover.lock().expect("failover lock") = Some(adopted);
    }
}

#[cfg(test)]
mod tests {
    use super::AppState;
    use crate::settings::Settings;
    use crate::urls::{self, Endpoints};

    #[test]
    fn adopted_failover_overrides_endpoints_until_settings_change() {
        let dir = std::env::temp_dir().join("meiva-app-state-failover");
        let state = AppState::new(dir.clone(), Settings::default());
        let primary = state.endpoints().expect("default endpoints");
        let origin = urls::parse_entry("https://meiva.example.com").expect("url");
        state.adopt_failover(Endpoints {
            entry: origin.clone(),
        });
        assert_eq!(state.endpoints().expect("adopted").entry, origin);

        state.update(Settings::default()).expect("save");
        assert_eq!(state.endpoints().expect("restored"), primary);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
