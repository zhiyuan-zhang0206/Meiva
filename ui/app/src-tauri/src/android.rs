//! Android specifics: native plugins and notification permission.
//!
//! Notifications on Android are raised only while the webview polls the host's
//! notification snapshot, never as a permanent foreground-service status bar item.

use tauri::plugin::{Builder as PluginBuilder, PluginHandle, TauriPlugin};
use tauri::{AppHandle, Manager, Runtime};

use serde::Deserialize;

use crate::notify::{notification_id, parse_pending_click_response, NotifyMode, PendingClick};

/// Java package the overlay installs the plugin class into. Must match
/// `identifier` in `tauri.conf.json`, which is what the Android project's
/// package name is derived from.
pub(crate) const PLUGIN_PACKAGE: &str = "com.meiva.app";
const SECRET_PLUGIN_CLASS: &str = "MeivaSecretPlugin";
const SECRET_PLUGIN_NAME: &str = "meivasecret";
const COOKIE_PLUGIN_CLASS: &str = "MeivaCookiePlugin";
const COOKIE_PLUGIN_NAME: &str = "meivacookie";
const CLICK_PLUGIN_CLASS: &str = "MeivaClickPlugin";
const CLICK_PLUGIN_NAME: &str = "meivaclick";
const CLICK_REMEMBER_COMMAND: &str = "remember";
const CLICK_RESOLVE_COMMAND: &str = "resolve";
const CLICK_FORGET_COMMAND: &str = "forget";

/// `run_mobile_plugin` must never be called on the Android main thread: the
/// JNI round-trip is serviced by the main looper, so a main-thread call
/// deadlocks waiting for the response it prevents. All command wrappers below
/// use the async API, and notification's synchronous public API runs on the
/// blocking executor for the same reason.

/// Managed handle to the Keystore plugin. A missing handle is never treated as
/// an empty secret when saving: storing a credential must fail closed.
#[derive(Clone)]
struct SecretPlugin<R: Runtime>(PluginHandle<R>);

/// Managed handle to the Android WebView cookie-store bridge. A missing handle
/// must fail native login rather than silently losing its session cookie.
#[derive(Clone)]
struct CookiePlugin<R: Runtime>(PluginHandle<R>);

/// Managed handle to the notification-click mailbox. A missing overlay means
/// the app continues without notification deep-link capture.
#[derive(Clone)]
struct ClickPlugin<R: Runtime>(PluginHandle<R>);

#[derive(serde::Deserialize)]
struct StoredSecret {
    secret: Option<String>,
}

#[derive(Deserialize)]
struct NotificationIdReply {
    id: i32,
}

/// Register the Kotlin Android-Keystore plugin.
pub fn secret_plugin<R: Runtime>() -> TauriPlugin<R> {
    PluginBuilder::new(SECRET_PLUGIN_NAME)
        .setup(|app, api| {
            match api.register_android_plugin(PLUGIN_PACKAGE, SECRET_PLUGIN_CLASS) {
                Ok(handle) => {
                    app.manage(SecretPlugin(handle));
                }
                Err(err) => log::error!("Keystore secret plugin unavailable: {err}"),
            }
            Ok(())
        })
        .build()
}

/// Register the Kotlin Android-WebView cookie plugin.
pub fn cookie_plugin<R: Runtime>() -> TauriPlugin<R> {
    PluginBuilder::new(COOKIE_PLUGIN_NAME)
        .setup(|app, api| {
            match api.register_android_plugin(PLUGIN_PACKAGE, COOKIE_PLUGIN_CLASS) {
                Ok(handle) => {
                    app.manage(CookiePlugin(handle));
                }
                Err(err) => log::error!("Android cookie plugin unavailable: {err}"),
            }
            Ok(())
        })
        .build()
}

/// Register the Kotlin notification-click plugin.
pub fn click_plugin<R: Runtime>() -> TauriPlugin<R> {
    PluginBuilder::new(CLICK_PLUGIN_NAME)
        .setup(|app, api| {
            match api.register_android_plugin(PLUGIN_PACKAGE, CLICK_PLUGIN_CLASS) {
                Ok(handle) => {
                    app.manage(ClickPlugin(handle));
                }
                // A missing class means the Android overlay was not applied.
                // The app still starts; it simply cannot capture click taps.
                Err(err) => log::error!("notification-click plugin unavailable: {err}"),
            }
            Ok(())
        })
        .build()
}

/// Resolve the native notification id through the click plugin, which stores the tap payload,
/// prunes entries for notifications no longer shown, and probes away from an occupied id.
async fn plugin_notification_id<R: Runtime>(
    app: &AppHandle<R>,
    command: &str,
    payload: serde_json::Value,
    fallback: i32,
) -> i32 {
    let Some(plugin) = app
        .try_state::<ClickPlugin<R>>()
        .map(|plugin| plugin.0.clone())
    else {
        return fallback;
    };
    // See the Android main-thread rule above: never use run_mobile_plugin here.
    match plugin
        .run_mobile_plugin_async::<NotificationIdReply>(command, payload)
        .await
    {
        Ok(reply) => reply.id,
        Err(err) => {
            log::error!("could not {command} notification click payload: {err}");
            fallback
        }
    }
}

/// Consume the pending notification click, if the Android overlay is present.
pub async fn take_pending_click<R: Runtime>(app: &AppHandle<R>) -> Option<PendingClick> {
    let Some(plugin) = app
        .try_state::<ClickPlugin<R>>()
        .map(|plugin| plugin.0.clone())
    else {
        return None;
    };
    // See the Android main-thread rule above: never use run_mobile_plugin here.
    match plugin
        .run_mobile_plugin_async::<serde_json::Value>("takePendingClick", serde_json::json!({}))
        .await
    {
        Ok(result) => {
            let pending = parse_pending_click_response(&result);
            if pending.is_none()
                && !result.is_null()
                && !result.as_object().is_some_and(|object| object.is_empty())
            {
                log::error!("notification click plugin returned an invalid payload: {result}");
            }
            pending
        }
        Err(err) => {
            log::error!("could not consume notification click: {err}");
            None
        }
    }
}

/// Store the access token after a successful native login only.
pub async fn save_secret_async<R: Runtime>(app: &AppHandle<R>, secret: &str) -> Result<(), String> {
    let plugin = app
        .try_state::<SecretPlugin<R>>()
        .map(|plugin| plugin.0.clone())
        .ok_or_else(|| "secure access-token storage is unavailable".to_string())?;
    // See the Android main-thread rule above: never use run_mobile_plugin here.
    plugin
        .run_mobile_plugin_async::<serde_json::Value>(
            "save",
            serde_json::json!({ "secret": secret }),
        )
        .await
        .map(|_| ())
        .map_err(|_| "could not save the access token securely".to_string())
}

/// Put a session cookie into Android WebView and wait until the cookie manager
/// accepts it. Unlike Wry's Android `set_cookie`, the native cookie manager
/// actually writes to the WebView cookie store.
pub async fn install_session_cookie_async<R: Runtime>(
    app: &AppHandle<R>,
    url: &str,
    cookie: String,
) -> Result<(), String> {
    let plugin = app
        .try_state::<CookiePlugin<R>>()
        .map(|plugin| plugin.0.clone())
        .ok_or_else(|| "Android session-cookie storage is unavailable".to_string())?;
    // See the Android main-thread rule above: never use run_mobile_plugin here.
    plugin
        .run_mobile_plugin_async::<serde_json::Value>(
            "set",
            serde_json::json!({ "url": url, "cookie": cookie }),
        )
        .await
        .map(|_| ())
        .map_err(|_| "could not install the session cookie".to_string())
}

/// Load and cache the Keystore token without blocking the Android main looper.
///
/// The first caller may observe no cached value while this request is in
/// flight; a read failure is equivalent to no startup credential.
pub async fn load_stored_secret<R: Runtime>(app: &AppHandle<R>) -> Option<String> {
    let state = app.state::<crate::state::AppState>();
    if state.android_secret_loaded() {
        return state.android_secret();
    }

    let Some(plugin) = app
        .try_state::<SecretPlugin<R>>()
        .map(|plugin| plugin.0.clone())
    else {
        return state.cache_android_secret_if_unloaded(None);
    };
    // The Android main-thread rule above requires this async JNI path.
    let secret = plugin
        .run_mobile_plugin_async::<StoredSecret>("get", serde_json::json!({}))
        .await
        .ok()
        .and_then(|stored| stored.secret);
    state.cache_android_secret_if_unloaded(secret)
}

/// Clear an explicitly removed Android token without affecting settings.json.
pub async fn clear_secret_async<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    let plugin = app
        .try_state::<SecretPlugin<R>>()
        .map(|plugin| plugin.0.clone())
        .ok_or_else(|| "secure access-token storage is unavailable".to_string())?;
    // See the Android main-thread rule above: never use run_mobile_plugin here.
    plugin
        .run_mobile_plugin_async::<serde_json::Value>("clear", serde_json::json!({}))
        .await
        .map(|_| ())
        .map_err(|_| "could not clear the access token".to_string())
}

/// Ask for Android notification permission without blocking the main looper.
pub async fn request_notification_permission_async<R: Runtime>(app: AppHandle<R>) {
    let result = tauri::async_runtime::spawn_blocking(move || {
        use tauri_plugin_notification::NotificationExt;

        let notifier = app.notification();
        match notifier.permission_state() {
            Ok(tauri_plugin_notification::PermissionState::Granted) => Ok(()),
            // Notification's public API is synchronous and calls
            // run_mobile_plugin internally, so this must stay off the main thread.
            _ => notifier
                .request_permission()
                .map(|_| ())
                .map_err(|err| err.to_string()),
        }
    })
    .await;
    match result {
        Ok(Err(err)) => log::warn!("notification permission request failed: {err}"),
        Err(err) => log::error!("notification permission task failed: {err}"),
        Ok(Ok(())) => {}
    }
}

/// Channel for a silent content update: low importance, so a replacement posts with no sound and
/// no heads-up banner. The plugin's default channel is the one that sounds.
const QUIET_CHANNEL: &str = "meiva_updates";

fn ensure_quiet_channel<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    use tauri_plugin_notification::{Channel, Importance, NotificationExt};

    app.notification()
        .create_channel(
            Channel::builder(QUIET_CHANNEL, "Updates")
                .description("Newer output from an agent you were already told about")
                .importance(Importance::Low)
                .build(),
        )
        .map_err(|err| err.to_string())
}

/// Render one notification on Android without synchronously invoking its plugin.
///
/// The notification id is derived from the tag, so the plugin (which cancels and re-posts a
/// visible notification of the same id) replaces the shown one. Re-posting alone would sound
/// again, so a replace goes through the quiet channel, and only when that notification is still
/// on screen: one the user swiped away is not brought back. A retract removes it by id.
pub async fn show_notification<R: Runtime>(
    app: AppHandle<R>,
    mode: NotifyMode,
    agent: String,
    tag: &str,
    title: String,
    body: String,
) {
    let base_id = notification_id(tag);
    let id = match mode {
        NotifyMode::Alert => {
            plugin_notification_id(
                &app,
                CLICK_REMEMBER_COMMAND,
                serde_json::json!({ "id": base_id, "tag": tag, "agent": agent }),
                base_id,
            )
            .await
        }
        NotifyMode::Replace => {
            plugin_notification_id(
                &app,
                CLICK_RESOLVE_COMMAND,
                serde_json::json!({ "id": base_id, "tag": tag }),
                base_id,
            )
            .await
        }
        NotifyMode::Retract => {
            plugin_notification_id(
                &app,
                CLICK_FORGET_COMMAND,
                serde_json::json!({ "id": base_id, "tag": tag }),
                base_id,
            )
            .await
        }
    };
    let result = tauri::async_runtime::spawn_blocking(move || {
        use tauri_plugin_notification::NotificationExt;

        // The notification plugin's calls all use run_mobile_plugin internally.
        let notifier = app.notification();
        match mode {
            NotifyMode::Retract => notifier
                .remove_active(vec![id])
                .map_err(|err| err.to_string()),
            NotifyMode::Alert => notifier
                .builder()
                .id(id)
                .title(&title)
                .body(&body)
                .show()
                .map_err(|err| err.to_string()),
            NotifyMode::Replace => {
                let shown = notifier.active().map_err(|err| err.to_string())?;
                if !shown.iter().any(|item| item.id() == id) {
                    return Ok(());
                }
                ensure_quiet_channel(&app)?;
                notifier
                    .builder()
                    .id(id)
                    .channel_id(QUIET_CHANNEL)
                    .title(&title)
                    .body(&body)
                    .show()
                    .map_err(|err| err.to_string())
            }
        }
    })
    .await;
    match result {
        Ok(Err(err)) => log::error!("could not show a notification: {err}"),
        Err(err) => log::error!("notification task failed: {err}"),
        Ok(Ok(())) => {}
    }
}

/// Startup wiring: load the cached credential and request notification permission.
///
/// Notifications are always on; the operating system's permission is the only
/// consent gate, so the request runs on every launch and the system remembers
/// the answer.
pub fn setup<R: Runtime>(app: &AppHandle<R>) {
    let handle = app.clone();
    tauri::async_runtime::spawn(async move {
        // Prime the cache asynchronously. Window startup uses the same loader
        // before it attempts auto-login, so no main-thread JNI call is needed.
        let _ = load_stored_secret(&handle).await;
        request_notification_permission_async(handle.clone()).await;
    });
}
