//! App state shared between the Tauri commands and the window plumbing.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use crate::origins::{self, Endpoints};
use crate::settings::Settings;

/// How long the gateway's answer to the access token stands. A console that is signed out again this
/// soon after a login will not be helped by presenting the same token once more.
const TOKEN_ANSWER_STANDS: Duration = Duration::from_secs(60);

/// Persisted settings and the browser endpoint chosen for this session.
pub struct AppState {
    config_dir: PathBuf,
    settings: Mutex<Settings>,
    /// Session-only endpoints adopted when the configured ones stopped answering;
    /// never persisted, dropped as soon as the settings change.
    failover: Mutex<Option<Endpoints>>,
    /// Numbers the connection attempts. Only the newest may move the window.
    attempt: AtomicU64,
    /// When the gateway last accepted or rejected the access token.
    token_answered: Mutex<Option<Instant>>,
}

impl AppState {
    pub fn new(config_dir: PathBuf, settings: Settings) -> Self {
        Self {
            config_dir,
            settings: Mutex::new(settings),
            failover: Mutex::new(None),
            attempt: AtomicU64::new(0),
            token_answered: Mutex::new(None),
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
        origins::resolve_checked(&self.settings(), cfg!(target_os = "android"))
    }

    /// Replace the settings and persist them. The caller decides what to do
    /// with the window afterwards (usually navigate to the new entry URL).
    pub fn update(&self, next: Settings) -> Result<(), String> {
        next.save(&self.config_dir)?;
        *self.settings.lock().expect("settings lock") = next;
        *self.failover.lock().expect("failover lock") = None;
        // In this order: `note_token_answer` then either sees a superseded attempt or is cleared.
        self.begin_attempt();
        *self.token_answered.lock().expect("token answer lock") = None;
        Ok(())
    }

    /// Supersede every earlier connection attempt and number the new one.
    pub fn begin_attempt(&self) -> u64 {
        self.attempt.fetch_add(1, Ordering::SeqCst) + 1
    }

    /// The newest connection attempt.
    pub fn current_attempt(&self) -> u64 {
        self.attempt.load(Ordering::SeqCst)
    }

    /// Whether nothing has superseded `attempt`.
    pub fn is_current_attempt(&self, attempt: u64) -> bool {
        self.current_attempt() == attempt
    }

    /// Serve `adopted` instead of the configured endpoints until the settings change.
    pub fn adopt_failover(&self, adopted: Endpoints) {
        *self.failover.lock().expect("failover lock") = Some(adopted);
    }

    /// Record that the gateway accepted or rejected the access token during `attempt`. The answer
    /// to a superseded attempt says nothing about the console open now, so it is dropped.
    pub fn note_token_answer(&self, attempt: u64) {
        let mut answered = self.token_answered.lock().expect("token answer lock");
        if self.is_current_attempt(attempt) {
            *answered = Some(Instant::now());
        }
    }

    /// The entry a signed-out console may be signed in to again: the address it was opened at, if
    /// the user configured it and the gateway has not just answered this token.
    pub fn entry_to_sign_in(&self) -> Option<Endpoints> {
        let opened = self.failover.lock().expect("failover lock").clone()?;
        let configured = origins::resolve_checked(&self.settings(), cfg!(target_os = "android"))?;
        let answered = *self.token_answered.lock().expect("token answer lock");
        let answer_stands = answered.is_some_and(|at| at.elapsed() < TOKEN_ANSWER_STANDS);
        (opened == configured && !answer_stands).then_some(opened)
    }
}

#[cfg(test)]
mod tests {
    use std::time::Instant;

    use super::{AppState, TOKEN_ANSWER_STANDS};
    use crate::origins::{self, Endpoints};
    use crate::settings::Settings;

    #[test]
    fn a_connection_attempt_is_superseded_by_a_retry_or_a_save() {
        let dir = std::env::temp_dir().join("meiva-app-state-attempt");
        let state = AppState::new(dir.clone(), Settings::default());
        let first = state.begin_attempt();
        let retry = state.begin_attempt();
        assert!(!state.is_current_attempt(first));
        assert!(state.is_current_attempt(retry));

        state.update(Settings::default()).expect("save");
        assert!(!state.is_current_attempt(retry));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn only_the_configured_entry_is_signed_in_again_and_not_right_after_an_answer() {
        let configured = "https://meiva.example.com";
        let settings = Settings {
            entry_url: Some(configured.to_string()),
            ..Settings::default()
        };
        let state = AppState::new(std::env::temp_dir(), settings);
        let opened_at = |raw: &str| Endpoints {
            entry: origins::parse_entry(raw).expect("url"),
        };
        assert_eq!(state.entry_to_sign_in(), None);

        state.adopt_failover(opened_at("https://backup.example.com"));
        assert_eq!(state.entry_to_sign_in(), None);

        state.adopt_failover(opened_at(configured));
        assert_eq!(state.entry_to_sign_in(), Some(opened_at(configured)));

        state.note_token_answer(state.current_attempt());
        assert_eq!(state.entry_to_sign_in(), None);

        let earlier = Instant::now().checked_sub(TOKEN_ANSWER_STANDS);
        *state.token_answered.lock().expect("token answer lock") = earlier;
        assert_eq!(state.entry_to_sign_in(), Some(opened_at(configured)));
    }

    #[test]
    fn a_token_answer_ends_with_the_settings_it_was_given_under() {
        let dir = std::env::temp_dir().join("meiva-app-state-token-answer");
        let state = AppState::new(dir.clone(), Settings::default());
        let earlier = state.begin_attempt();
        state.note_token_answer(earlier);

        let next = Settings {
            entry_url: Some("https://next.example.com".to_string()),
            ..Settings::default()
        };
        state.update(next).expect("save");
        let opened = state.endpoints().expect("next endpoints");
        state.adopt_failover(opened.clone());
        assert_eq!(state.entry_to_sign_in(), Some(opened.clone()));

        state.note_token_answer(earlier);
        assert_eq!(state.entry_to_sign_in(), Some(opened));

        state.note_token_answer(state.current_attempt());
        assert_eq!(state.entry_to_sign_in(), None);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn adopted_failover_overrides_endpoints_until_settings_change() {
        let dir = std::env::temp_dir().join("meiva-app-state-failover");
        let state = AppState::new(dir.clone(), Settings::default());
        let primary = state.endpoints().expect("default endpoints");
        let origin = origins::parse_entry("https://meiva.example.com").expect("url");
        state.adopt_failover(Endpoints {
            entry: origin.clone(),
        });
        assert_eq!(state.endpoints().expect("adopted").entry, origin);

        state.update(Settings::default()).expect("save");
        assert_eq!(state.endpoints().expect("restored"), primary);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
