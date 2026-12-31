//! The IPC surface the injected scripts and the bundled pages call.
//!
//! Every command is deliberately small and side-effect-explicit. Remote pages
//! (the console itself) reach these only through the runtime capability the
//! app grants for the configured gate origin — see `window::grant_remote_ipc`.

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Runtime, State, WebviewWindow};

use crate::notify::{is_valid_agent, validate_notification, NotifyMode, PendingClick};
use crate::state::AppState;
use crate::{external, window};

/// What the injected prelude publishes as `window.__MEIVA_APP__`, and what the
/// bundled pages read back through `app_config`.
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AppConfig {
    pub version: String,
    pub platform: &'static str,
    pub entry_url: Option<String>,
}

/// What the bundled setup and failure screens read. The backup addresses stay out of
/// [`AppConfig`], which every console page receives.
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SetupConfig {
    #[serde(flatten)]
    pub app: AppConfig,
    pub backup_urls: Vec<String>,
    /// Every address the last connection attempt tried, in order.
    pub tried_urls: Vec<String>,
}

/// Where the user is sent when the in-app update path cannot run. The release
/// workflow keeps this page pointing at the newest rolling build.
const UPDATE_DOWNLOAD_PAGE: &str = "https://github.com/zhiyuan-zhang0206/Meiva/releases/latest";

impl AppConfig {
    pub fn build<R: Runtime>(app: &AppHandle<R>, state: &AppState) -> Self {
        let endpoints = state.endpoints();
        Self {
            version: app.package_info().version.to_string(),
            platform: std::env::consts::OS,
            entry_url: endpoints.as_ref().map(|e| e.entry.to_string()),
        }
    }
}

/// Fields the bundled onboarding page may change. Absent fields are untouched,
/// so the page never has to round-trip settings it does not own.
#[derive(Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct SettingsPatch {
    pub entry_url: Option<String>,
    pub backup_urls: Option<Vec<String>>,
    /// Android only: optional first-login access token; never persisted here.
    pub access_token: Option<String>,
    pub auto_login: Option<bool>,
}

#[tauri::command]
pub fn app_config(app: AppHandle, state: State<'_, AppState>) -> SetupConfig {
    let settings = state.settings();
    let tried = crate::origins::resolve(&settings).map_or_else(Vec::new, |primary| {
        let fallbacks = crate::origins::endpoint_candidates::fallback_candidates(
            &settings,
            &primary.entry,
            cfg!(desktop),
        );
        std::iter::once(primary.entry).chain(fallbacks).collect()
    });
    SetupConfig {
        app: AppConfig::build(&app, &state),
        backup_urls: settings.backup_urls,
        tried_urls: tried.iter().map(ToString::to_string).collect(),
    }
}

#[tauri::command]
pub fn app_open_external(app: AppHandle, url: String) -> Result<(), String> {
    external::open_external(&app, &url)
}

/// Refuse a cleartext server address outside private network space.
///
/// This is the range policy Android's network security config is meant to
/// carry and cannot express (`ui/app/android/network_security_config.xml`), so
/// it lives here instead. A user pointing the desktop app at an address
/// is not the threat model this
/// guards, and localhost is the overwhelming case there.
fn check_cleartext_target(url: &tauri::Url) -> Result<(), String> {
    #[cfg(target_os = "android")]
    if !crate::origins::is_private_host(url) {
        return Err(format!(
            "{url} is not on a private network — plain HTTP would send your \
             session cookie in the clear. Use a private address or https."
        ));
    }
    #[cfg(not(target_os = "android"))]
    let _ = url;
    Ok(())
}

/// The form in which a user-supplied address is stored.
///
/// Validate before persisting: a stored address that cannot be parsed would strand the app on
/// the onboarding screen with no way back.
fn accept_address(raw: &str) -> Result<String, String> {
    let url = crate::origins::normalize_server_address(raw)?;
    check_cleartext_target(&url)?;
    Ok(url.to_string())
}

/// Persist a settings patch and queue the resulting entry-window update.
#[tauri::command]
pub async fn app_save_settings(
    app: AppHandle,
    state: State<'_, AppState>,
    patch: SettingsPatch,
) -> Result<(), String> {
    let mut settings = state.settings();
    if let Some(raw) = patch.entry_url {
        settings.entry_url = Some(accept_address(&raw)?);
    }
    if let Some(raw) = patch.backup_urls {
        settings.backup_urls = raw
            .iter()
            .map(|address| accept_address(address))
            .collect::<Result<_, _>>()?;
    }
    if let Some(value) = patch.auto_login {
        settings.auto_login = value;
    }
    #[cfg(target_os = "android")]
    let reuse_session = if let Some(token) = patch.access_token {
        if token.is_empty() {
            crate::android::clear_secret_async(&app).await?;
        } else {
            let endpoints = crate::origins::resolve_checked(&settings, true)
                .ok_or_else(|| "server address cannot be resolved".to_string())?;
            crate::autologin::login(&app, &endpoints, &token)
                .await
                .map_err(|err| err.message())?;
            crate::android::save_secret_async(&app, &token).await?;
        }
        true
    } else {
        false
    };
    #[cfg(not(target_os = "android"))]
    let reuse_session = false;
    state.update(settings)?;
    let handle = app.clone();
    app.run_on_main_thread(move || window::open_saved_entry(&handle, reuse_session))
        .map_err(|err| format!("could not open the saved address: {err}"))?;
    Ok(())
}

/// Try opening the entry again (the "Retry" button).
#[tauri::command]
pub fn app_retry_entry(app: AppHandle) {
    window::open_entry(&app);
}

/// Open the bundled settings screen. Remote console pages can ask to show this
/// page but cannot persist settings themselves; only the bundled origin has
/// `app_save_settings` permission.
#[tauri::command]
pub fn app_open_settings(app: AppHandle, unavailable_hosts: Option<Vec<String>>) {
    window::open_settings(&app, unavailable_hosts.as_deref().unwrap_or_default());
}

/// Log the console in again after its session ended. `true` means a new session cookie is in place
/// and the page should load again; an error means the login failed for good.
#[tauri::command]
pub async fn app_sign_in(app: AppHandle, window: WebviewWindow) -> Result<bool, String> {
    window::sign_in_again(&app, &window)
        .await
        .map_err(|err| err.message())
}

/// The height of the console's top bar, which the macOS window buttons are centred in, or `None`
/// while no bar is under them.
#[tauri::command]
pub fn app_set_titlebar_height(window: WebviewWindow, height: Option<f64>) -> Result<(), String> {
    if height.is_some_and(|height| !(20.0..=80.0).contains(&height)) {
        return Err("title bar height must be between 20 and 80 points".to_string());
    }
    #[cfg(target_os = "macos")]
    crate::window_buttons::set_bar(&window, height);
    #[cfg(not(target_os = "macos"))]
    let _ = window;
    Ok(())
}

/// Render one notification snapshot entry: raise it, silently replace the content of the one
/// already shown under the same `tag`, or retract it. The host derives the snapshot from agent
/// state; this only renders it with the platform's own notification surface (see `desktop.rs`
/// and `android.rs` for what each platform can do).
#[tauri::command]
pub async fn app_notify(
    app: AppHandle,
    mode: NotifyMode,
    agent: String,
    tag: String,
    title: String,
    body: String,
) -> Result<(), String> {
    validate_notification(mode, &tag, &title, &body)?;
    if !is_valid_agent(&agent) {
        return Err("notification agent must be a UUIDv7".to_string());
    }
    #[cfg(target_os = "android")]
    crate::android::show_notification(app, mode, agent, &tag, title, body).await?;
    #[cfg(not(target_os = "android"))]
    crate::desktop::show_notification(&app, mode, agent, &tag, title, body);
    Ok(())
}

/// Consume an Android or macOS notification tap once the authenticated console is ready.
#[tauri::command]
pub async fn app_take_pending_click(app: AppHandle) -> Option<PendingClick> {
    #[cfg(target_os = "android")]
    {
        crate::android::take_pending_click(&app).await
    }
    #[cfg(target_os = "macos")]
    {
        let _ = app;
        crate::notify::macos::take_pending_click()
    }
    #[cfg(not(any(target_os = "android", target_os = "macos")))]
    {
        let _ = app;
        log::debug!("notification-click capture is only available on Android and macOS");
        None
    }
}

/// What the About surface shows about the running build.
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdateInfo {
    pub version_name: String,
    /// Android build number; the desktop bundle has no equivalent.
    pub version_code: Option<u64>,
}

/// The result of one update check. `status` is the closed set both surfaces
/// render; `reason` carries a stable code, never a technical string.
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdateCheck {
    pub status: &'static str,
    pub reason: Option<&'static str>,
    pub current_version_code: Option<u64>,
    pub latest_version_name: Option<String>,
    pub latest_version_code: Option<u64>,
    pub download_page: &'static str,
}

/// What `app_install_update` did, or why it stopped.
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct InstallOutcome {
    pub status: &'static str,
    pub reason: Option<&'static str>,
    pub download_page: &'static str,
}

impl UpdateCheck {
    fn new(status: &'static str) -> Self {
        Self {
            status,
            reason: None,
            current_version_code: None,
            latest_version_name: None,
            latest_version_code: None,
            download_page: UPDATE_DOWNLOAD_PAGE,
        }
    }

    #[cfg(target_os = "android")]
    fn with_reason(mut self, reason: &'static str) -> Self {
        self.reason = Some(reason);
        self
    }
}

fn install_outcome(status: &'static str, reason: Option<&'static str>) -> InstallOutcome {
    InstallOutcome {
        status,
        reason,
        download_page: UPDATE_DOWNLOAD_PAGE,
    }
}

#[cfg(target_os = "android")]
async fn check_update(app: &AppHandle) -> UpdateCheck {
    let installed = match crate::update::android::version_code(app).await {
        Ok(code) => code,
        Err(failure) => return UpdateCheck::new("failed").with_reason(failure.code()),
    };
    let mut check = UpdateCheck::new("current");
    check.current_version_code = Some(installed);
    match crate::update::android::check(installed).await {
        Ok(Some(manifest)) => {
            check.status = "available";
            check.latest_version_name = Some(manifest.version_name);
            check.latest_version_code = Some(manifest.version_code);
        }
        Ok(None) => {}
        Err(failure) => {
            check.status = "failed";
            check.reason = Some(failure.code());
        }
    }
    check
}

#[cfg(target_os = "android")]
async fn install_update(app: &AppHandle) -> InstallOutcome {
    use crate::update::android::InstallState;

    match crate::update::android::install(app).await {
        Ok(InstallState::InstallerOpened) => install_outcome("installer-opened", None),
        Ok(InstallState::PermissionRequired) => install_outcome("permission-required", None),
        Ok(InstallState::Current) => install_outcome("current", None),
        Err(failure) => install_outcome("failed", Some(failure.code())),
    }
}

/// Installed version name and build number, read without touching the network.
#[tauri::command]
pub async fn app_update_info(app: AppHandle) -> UpdateInfo {
    let version_name = app.package_info().version.to_string();
    #[cfg(target_os = "android")]
    let version_code = crate::update::android::version_code(&app).await.ok();
    #[cfg(not(target_os = "android"))]
    let version_code = None;
    UpdateInfo {
        version_name,
        version_code,
    }
}

/// Read the published build manifest once and compare it with this install.
#[tauri::command]
pub async fn app_check_update(app: AppHandle) -> UpdateCheck {
    #[cfg(target_os = "android")]
    {
        check_update(&app).await
    }
    #[cfg(not(target_os = "android"))]
    {
        let _ = &app;
        UpdateCheck::new("unsupported")
    }
}

/// Download the published build, verify it, and open the system installer.
#[tauri::command]
pub async fn app_install_update(app: AppHandle) -> InstallOutcome {
    #[cfg(target_os = "android")]
    {
        install_update(&app).await
    }
    #[cfg(not(target_os = "android"))]
    {
        let _ = &app;
        install_outcome("failed", Some("unsupported"))
    }
}

#[cfg(test)]
mod tests {
    use super::{AppConfig, InstallOutcome, SettingsPatch, SetupConfig, UpdateCheck, UpdateInfo};
    use crate::command_names::COMMANDS;
    use crate::window::REMOTE_PERMISSIONS;

    const IPC_FIXTURE: &str = include_str!("../tests/fixtures/app_ipc_payloads.json");

    fn ipc_fixture() -> serde_json::Value {
        serde_json::from_str(IPC_FIXTURE).expect("shared IPC fixture must parse")
    }

    fn static_str(value: &str) -> &'static str {
        match value {
            "available" => "available",
            "current" => "current",
            "failed" => "failed",
            "unsupported" => "unsupported",
            "installer-opened" => "installer-opened",
            "permission-required" => "permission-required",
            "network" => "network",
            "bridge" => "bridge",
            "digest" => "digest",
            "install" => "install",
            "manifest" => "manifest",
            "storage" => "storage",
            "too-large" => "too-large",
            other => panic!("unexpected fixture status/reason {other:?}"),
        }
    }

    /// The static capability, read as text: a command is reachable from the
    /// app's own pages only if its `allow-*` permission is listed there.
    const LOCAL_CAPABILITY: &str = include_str!("../capabilities/local.json");

    /// `tauri-build` derives permission identifiers by kebab-casing the command.
    fn permission_of(command: &str) -> String {
        format!("allow-{}", command.replace('_', "-"))
    }

    /// A command nobody is allowed to call is dead IPC — usually a command
    /// added to `command_names.rs` and to the handler, but never granted. The
    /// symptom in the app is a silent "not allowed by ACL" rejection inside a
    /// webview, which is expensive to trace back to a missing capability line.
    #[test]
    fn every_command_is_reachable_from_at_least_one_surface() {
        for command in COMMANDS {
            let permission = permission_of(command);
            let granted = LOCAL_CAPABILITY.contains(&permission)
                || REMOTE_PERMISSIONS.contains(&permission.as_str());
            assert!(
                granted,
                "{command} is registered but no capability grants it"
            );
        }
    }

    /// The reverse direction: a capability naming a command that no longer
    /// exists fails the build under `tauri-build`'s validation, but the remote
    /// list is assembled at runtime and would only fail on a live device.
    #[test]
    fn the_remote_grant_names_only_real_commands() {
        let known: Vec<String> = COMMANDS.iter().map(|c| permission_of(c)).collect();
        for permission in REMOTE_PERMISSIONS {
            assert!(
                known.iter().any(|k| k == permission),
                "{permission} is granted to the console but matches no command"
            );
        }
    }

    #[test]
    fn no_ipc_command_can_read_a_local_credential() {
        assert!(!COMMANDS
            .iter()
            .any(|command| command.contains("secret") || command.contains("token")));
    }

    #[test]
    fn ipc_fixture_commands_are_registered() {
        let fixture = ipc_fixture();
        for command in fixture["commands"].as_array().expect("commands") {
            let name = command.as_str().expect("command name");
            assert!(COMMANDS.contains(&name), "{name} is not registered");
        }
    }

    #[test]
    fn app_config_matches_the_shared_ipc_payload() {
        let fixture = ipc_fixture();
        let config = AppConfig {
            version: "1.2.3".to_string(),
            platform: "android",
            entry_url: Some("http://127.0.0.1:8290/".to_string()),
        };
        assert_eq!(
            serde_json::to_value(&config).expect("serialize AppConfig"),
            fixture["app_config"]
        );
    }

    #[test]
    fn setup_config_matches_the_shared_ipc_payload() {
        let fixture = ipc_fixture();
        let config = SetupConfig {
            app: AppConfig {
                version: "1.2.3".to_string(),
                platform: "android",
                entry_url: Some("http://127.0.0.1:8290/".to_string()),
            },
            backup_urls: vec!["https://meiva.example.com/".to_string()],
            tried_urls: vec![
                "http://127.0.0.1:8290/".to_string(),
                "https://meiva.example.com/".to_string(),
            ],
        };
        assert_eq!(
            serde_json::to_value(&config).expect("serialize SetupConfig"),
            fixture["setup_config"]
        );
    }

    #[test]
    fn settings_patch_matches_the_shared_ipc_payloads() {
        let fixture = ipc_fixture();
        let full: SettingsPatch = serde_json::from_value(fixture["settings_patch"].clone())
            .expect("deserialize SettingsPatch");
        assert_eq!(full.entry_url.as_deref(), Some("box.local"));
        assert_eq!(full.access_token.as_deref(), Some("fixture-token"));
        assert_eq!(full.auto_login, Some(false));
        assert_eq!(
            full.backup_urls.as_deref(),
            Some(["https://meiva.example.com".to_string()].as_slice())
        );
        let partial: SettingsPatch =
            serde_json::from_value(fixture["settings_patch_partial"].clone())
                .expect("deserialize partial SettingsPatch");
        assert_eq!(partial.entry_url.as_deref(), Some("box.local"));
        assert_eq!(partial.backup_urls, None);
        assert_eq!(partial.access_token, None);
        assert_eq!(partial.auto_login, None);
    }

    #[test]
    fn update_info_matches_the_shared_ipc_payloads() {
        let fixture = ipc_fixture();
        let android = UpdateInfo {
            version_name: "1.2.3".to_string(),
            version_code: Some(1_000_007),
        };
        assert_eq!(
            serde_json::to_value(&android).expect("serialize UpdateInfo"),
            fixture["update_info"]
        );
        let desktop = UpdateInfo {
            version_name: "1.2.3".to_string(),
            version_code: None,
        };
        assert_eq!(
            serde_json::to_value(&desktop).expect("serialize desktop UpdateInfo"),
            fixture["update_info_desktop"]
        );
    }

    #[test]
    fn update_checks_and_install_outcomes_match_the_shared_ipc_payloads() {
        let fixture = ipc_fixture();
        for case in fixture["update_checks"].as_array().expect("update_checks") {
            let value = &case["value"];
            let check = UpdateCheck {
                status: static_str(value["status"].as_str().expect("status")),
                reason: value["reason"].as_str().map(static_str),
                current_version_code: value["currentVersionCode"].as_u64(),
                latest_version_name: value["latestVersionName"].as_str().map(str::to_string),
                latest_version_code: value["latestVersionCode"].as_u64(),
                download_page: super::UPDATE_DOWNLOAD_PAGE,
            };
            assert_eq!(
                serde_json::to_value(&check).expect("serialize UpdateCheck"),
                *value,
                "{}",
                case["name"]
            );
        }
        for case in fixture["install_outcomes"]
            .as_array()
            .expect("install_outcomes")
        {
            let value = &case["value"];
            let outcome = InstallOutcome {
                status: static_str(value["status"].as_str().expect("status")),
                reason: value["reason"].as_str().map(static_str),
                download_page: super::UPDATE_DOWNLOAD_PAGE,
            };
            assert_eq!(
                serde_json::to_value(&outcome).expect("serialize InstallOutcome"),
                *value,
                "{}",
                case["name"]
            );
        }
    }
}
