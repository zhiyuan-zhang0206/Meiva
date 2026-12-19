//! The main window: what it loads, what it may navigate to, and what happens
//! when the gate is not there.
//!
//! The app owns exactly one window. Desktop rebuilds it whenever the resolved
//! endpoints change; Android refreshes the injected prelude and navigates the
//! existing webview because rebuilding wedges wry's Android IPC pipe.

use std::time::{Duration, Instant};

use reqwest::blocking::Client;
use reqwest::redirect::Policy;
use reqwest::StatusCode;
use tauri::{AppHandle, Manager, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

use crate::commands::AppConfig;
use crate::state::AppState;
use crate::urls::Endpoints;
use crate::{external, urls};

pub const MAIN_WINDOW: &str = "main";

/// Overall entry probe budget. A failed connection must settle to a readable
/// recovery screen within the same 30-second budget the app UI displays.
const RETRY_BUDGET: Duration = Duration::from_secs(30);
const RETRY_INTERVAL: Duration = Duration::from_secs(3);
/// HTTP answers matter here: TCP can accept then leave a webview hanging.
const PROBE_TIMEOUT: Duration = Duration::from_secs(4);

/// Bundled screens, addressed by fragment on the app's own `index.html`.
const SETUP_PAGE: &str = "index.html#setup";
const CONNECTING_PAGE: &str = "index.html#connecting";

/// Open the main window for the current settings and start the reachability
/// watchdog.
///
/// With no server configured this opens the onboarding page instead; with one
/// configured it opens the gate directly, so the happy path costs no extra
/// round trip.
pub fn open_entry(app: &AppHandle) {
    let state = app.state::<AppState>();
    let endpoints = state.endpoints();

    #[cfg(target_os = "android")]
    if let (Some(window), Some(endpoints)) =
        (app.get_webview_window(MAIN_WINDOW), endpoints.clone())
    {
        grant_remote_ipc(app, &endpoints.entry);
        let navigation_window = window.clone();
        let entry_url = endpoints.entry.clone();
        if let Err(err) = window.eval_with_callback(prelude(app), move |_| {
            if let Err(err) = navigation_window.navigate(entry_url.clone()) {
                log::error!("could not navigate the Android window to {entry_url}: {err}");
            }
        }) {
            log::error!("could not refresh the Android window prelude: {err}");
        }
        attach_entry(app, window, endpoints);
        return;
    }

    if let Some(existing) = app.get_webview_window(MAIN_WINDOW) {
        // destroy(), not close(): close() goes through the CloseRequested
        // handler, which on desktop means "hide to tray" — the opposite of what
        // a rebuild wants.
        let _ = existing.destroy();
    }

    if let Some(endpoints) = &endpoints {
        grant_remote_ipc(app, &endpoints.entry);
    }

    let target = match &endpoints {
        Some(endpoints) => WebviewUrl::External(endpoints.entry.clone()),
        None => WebviewUrl::App(SETUP_PAGE.into()),
    };

    let window = match build(app, target) {
        Ok(window) => window,
        Err(err) => {
            log::error!("could not create the main window: {err}");
            return;
        }
    };

    #[cfg(desktop)]
    crate::desktop::attach_window_behavior(&window);

    if let Some(endpoints) = endpoints {
        attach_entry(app, window, endpoints);
    }
}

/// Start platform login and readiness work after a window starts or its Android
/// prelude has refreshed and it has navigated to the current entry URL.
fn attach_entry(app: &AppHandle, window: WebviewWindow, endpoints: Endpoints) {
    #[cfg(desktop)]
    if app.state::<AppState>().settings().auto_login {
        if let Some(token) = crate::autologin::local_token() {
            crate::autologin::start(window.clone(), endpoints.clone(), token);
        }
    }
    #[cfg(target_os = "android")]
    if !app.state::<AppState>().take_skip_next_android_autologin() {
        let handle = app.clone();
        let login_window = window.clone();
        let login_endpoints = endpoints.clone();
        tauri::async_runtime::spawn(async move {
            if let Some(token) = crate::android::load_stored_secret(&handle).await {
                crate::autologin::start(handle, login_window, login_endpoints, token);
            }
        });
    }
    watch_entry(app.clone(), window, endpoints.entry);
}

/// Brand Moonlight White (`#F0F2F4`) for light mode, Brand Coal Black (`#292824`)
/// for dark mode — matching `ui/web/src/app/globals.css`, the Gate's `theme.css`,
/// and `app-ui/index.html` so loading transitions never flash black in light mode.
pub const LIGHT_BG: tauri::webview::Color = tauri::webview::Color(0xf0, 0xf2, 0xf4, 0xff);
pub const DARK_BG: tauri::webview::Color = tauri::webview::Color(0x29, 0x28, 0x24, 0xff);

pub const fn theme_background_color(theme: tauri::Theme) -> tauri::webview::Color {
    match theme {
        tauri::Theme::Dark => DARK_BG,
        _ => LIGHT_BG,
    }
}

/// Create the window with the platform's script set attached.
fn build(app: &AppHandle, target: WebviewUrl) -> tauri::Result<WebviewWindow> {
    let navigation_handle = app.clone();
    let page_load_handle = app.clone();

    #[allow(unused_mut)]
    let mut builder = WebviewWindowBuilder::new(app, MAIN_WINDOW, target)
        .title("Meiva")
        .inner_size(1280.0, 840.0)
        .min_inner_size(960.0, 640.0)
        .background_color(LIGHT_BG)
        .initialization_script(prelude(app))
        .initialization_script(include_str!("../scripts/nav-guard.js"))
        // Same-window navigation resolves its allowlist from live settings, so
        // Android's in-place post-save navigation reaches the new gate. Other
        // URLs are cancelled here and handed to the external opener.
        .on_navigation(move |url| {
            let allowed = navigation_handle.state::<AppState>().endpoints();
            if urls::is_allowed_nav(url, allowed.as_ref()) {
                return true;
            }
            let _ = external::open_external(&navigation_handle, url.as_str());
            false
        })
        .on_page_load(move |window, _payload| {
            #[cfg(target_os = "macos")]
            if _payload.event() == tauri::webview::PageLoadEvent::Started {
                let _ = window.set_title_bar_style(tauri::TitleBarStyle::Transparent);
            }
            let script = format!(
                "{}window.dispatchEvent(new Event('meiva-app-config'));",
                prelude(&page_load_handle),
            );
            if let Err(err) = window.eval(&script) {
                log::error!("could not refresh the app config after page load: {err}");
            }
        });

    #[cfg(target_os = "macos")]
    {
        builder = builder
            .hidden_title(true)
            .title_bar_style(tauri::TitleBarStyle::Transparent)
            .traffic_light_position(tauri::LogicalPosition::new(12.0, 16.0))
            .initialization_script(include_str!("../scripts/macos-titlebar.js"));
    }

    #[cfg(any(target_os = "macos", target_os = "android"))]
    {
        builder = builder.initialization_script(include_str!("../scripts/notify-bridge.js"));
    }

    #[cfg(target_os = "android")]
    {
        builder = builder.initialization_script(include_str!("../scripts/update-check.js"));
    }

    let window = builder.build()?;
    #[cfg(target_os = "macos")]
    enable_back_forward_navigation_gestures(&window);
    if let Ok(theme) = window.theme() {
        let _ = window.set_background_color(Some(theme_background_color(theme)));
    }
    Ok(window)
}

/// Re-enable Safari-style two-finger trackpad back/forward swipe gestures on macOS.
///
/// `wry` defaults `WKWebView.allowsBackForwardNavigationGestures` to `NO` and Tauri's
/// `WebviewWindowBuilder` does not expose a setter for it, so desktop users lose native
/// browser back/forward trackpad gestures unless we turn it on directly on the underlying
/// `WKWebView`.
#[cfg(target_os = "macos")]
fn enable_back_forward_navigation_gestures(window: &WebviewWindow) {
    if let Err(err) = window.with_webview(|webview| {
        // SAFETY: `webview.inner()` is the `WKWebView*` backing this Tauri window, and
        // `with_webview` runs the closure on the main thread where AppKit/WebKit calls belong.
        unsafe {
            set_allows_back_forward_navigation_gestures(webview.inner().cast(), true);
        }
    }) {
        log::warn!("could not enable macOS back/forward navigation gestures: {err}");
    }
}

#[cfg(target_os = "macos")]
unsafe fn set_allows_back_forward_navigation_gestures(
    wk_webview: *mut objc2::runtime::AnyObject,
    enabled: bool,
) {
    if wk_webview.is_null() {
        return;
    }
    let _: () = objc2::msg_send![wk_webview, setAllowsBackForwardNavigationGestures: enabled];
}

/// `window.__MEIVA_APP__` — the host shell bridge object the console and the
/// injected scripts read. Serialized rather than templated so a URL can never
/// break out of the string it sits in; `Object.assign` preserves runtime bridge
/// state (such as `update`) across page-load config refreshes.
fn prelude(app: &AppHandle) -> String {
    let state = app.state::<AppState>();
    let config = AppConfig::build(app, &state);
    let json = serde_json::to_string(&config).unwrap_or_else(|_| "null".to_string());
    format!(
        "window.__MEIVA_APP__ = Object.assign(window.__MEIVA_APP__ || {{}}, {json}, {{\
         invoke: function(cmd, args) {{ return window.__TAURI_INTERNALS__.invoke(cmd, args); }}\
         }});"
    )
}

/// Let the console's own origin — and only it — reach the app commands the
/// injected scripts need.
///
/// The gate address is user configuration, so this capability cannot be a
/// static file; it is added at runtime for the origin actually loaded. The
/// grant is narrow on purpose: the console can open external links, settings,
/// and render native notifications, but it cannot read local credentials or
/// persist a new server address.
fn grant_remote_ipc(app: &AppHandle, entry: &Url) {
    use tauri::ipc::CapabilityBuilder;

    let origin = entry.origin().ascii_serialization();
    let mut capability = CapabilityBuilder::new(capability_identifier(&origin))
        .remote(format!("{origin}/*"))
        .local(false)
        .window(MAIN_WINDOW);
    for permission in REMOTE_PERMISSIONS {
        capability = capability.permission(*permission);
    }
    #[cfg(target_os = "macos")]
    {
        capability = capability
            .permission("core:window:allow-is-fullscreen")
            .permission("core:window:allow-set-title-bar-style")
            .permission("core:window:allow-start-dragging")
            .permission("core:window:allow-internal-toggle-maximize");
    }
    if let Err(err) = app.add_capability(capability) {
        log::error!("could not grant IPC access to {origin}: {err}");
    }
}

/// What the console's origin is allowed to call. Strictly what the injected
/// scripts need — the app's settings commands are deliberately absent, so a
/// page cannot re-point the app at a server of its choosing.
pub const REMOTE_PERMISSIONS: &[&str] = &[
    "allow-app-open-external",
    "allow-app-open-settings",
    "allow-app-notify",
    "allow-app-take-pending-click",
    "allow-app-check-update",
    "allow-app-install-update",
];

fn capability_identifier(origin: &str) -> String {
    use std::collections::hash_map::DefaultHasher;
    use std::hash::{Hash, Hasher};

    let mut hasher = DefaultHasher::new();
    origin.hash(&mut hasher);
    format!("remote-console-{:x}", hasher.finish())
}

/// Navigate the existing window to the app-owned settings page.
pub fn open_settings(app: &AppHandle) {
    match app.get_webview_window(MAIN_WINDOW) {
        Some(window) => navigate_to_page(&window, SETUP_PAGE),
        None => open_entry(app),
    }
}

/// The user-facing category for an exhausted HTTP probe budget.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum EntryFailure {
    Unreachable,
    Http,
    UpdateWindow,
}

impl EntryFailure {
    const fn query_value(self) -> &'static str {
        match self {
            Self::Unreachable => "unreachable",
            Self::Http => "http",
            Self::UpdateWindow => "update-window",
        }
    }

    /// Preserve the most actionable observation across retry attempts.
    const fn combine(self, next: Self) -> Self {
        match (self, next) {
            (_, Self::UpdateWindow) | (Self::UpdateWindow, _) => Self::UpdateWindow,
            (_, Self::Http) | (Self::Http, _) => Self::Http,
            _ => Self::Unreachable,
        }
    }
}

/// Watch the entry URL and swap the window between the console and the bundled
/// status screens.
///
/// The first probe runs against a window that is already loading the gate: if
/// the gate answers, nothing happens at all and the user never sees an app
/// screen. Only a failure escalates to "Connecting…"; the 30-second budget
/// then ends at a classified recovery screen.
fn watch_entry(app: AppHandle, window: WebviewWindow, entry: Url) {
    let client = match Client::builder()
        .timeout(PROBE_TIMEOUT)
        .redirect(Policy::none())
        .build()
    {
        Ok(client) => client,
        Err(err) => {
            log::error!("could not build the entry probe client: {err}");
            navigate_to_page(&window, &unreachable_page(EntryFailure::Http));
            return;
        }
    };
    std::thread::spawn(move || {
        let deadline = Instant::now() + RETRY_BUDGET;
        let mut attempt = 0;
        let mut failure = EntryFailure::Unreachable;
        loop {
            match probe_entry(&client, &entry) {
                Ok(()) => {
                    // Recovered after a visible failure — put the console back.
                    if attempt > 0 {
                        let _ = window.navigate(entry.clone());
                    }
                    return;
                }
                Err(next) => failure = failure.combine(next),
            }
            if fail_over(&app, &window, &entry) {
                return;
            }
            if attempt == 0 {
                navigate_to_page(&window, CONNECTING_PAGE);
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                log::error!(
                    "{entry} did not answer within {} seconds",
                    RETRY_BUDGET.as_secs()
                );
                navigate_to_page(&window, &unreachable_page(failure));
                return;
            }
            std::thread::sleep(RETRY_INTERVAL.min(remaining));
            attempt += 1;
        }
    });
}

/// The primary entry stopped answering: probe the fallback routes in order
/// (loopback, configured Tailscale host, public HTTPS) and move the window to
/// the first that is healthy. The adopted endpoints live in `AppState` only, so
/// navigation is allowed there and the next launch tries the configured entry
/// first again. Returns whether the window was moved.
fn fail_over(app: &AppHandle, window: &WebviewWindow, primary: &Url) -> bool {
    let state = app.state::<AppState>();
    let Some(adopted) = crate::endpoint_candidates::failover_endpoints(
        &state.settings(),
        primary,
        cfg!(desktop),
        cfg!(target_os = "android"),
        crate::endpoint_candidates::probe_healthz,
    ) else {
        return false;
    };
    log::warn!("{primary} is down; failing over to {}", adopted.entry);
    state.adopt_failover(adopted.clone());
    grant_remote_ipc(app, &adopted.entry);
    if window.navigate(adopted.entry.clone()).is_err() {
        return false;
    }
    #[cfg(desktop)]
    if state.settings().auto_login {
        if let Some(token) = crate::autologin::local_token() {
            crate::autologin::start(window.clone(), adopted, token);
        }
    }
    true
}

/// HTTP GET probe for the console root. A listening TCP socket is insufficient:
/// it can accept a webview connection then hang forever. The console's normal
/// signed-out answers (401/403) are still healthy HTTP responses.
fn probe_entry(client: &Client, url: &Url) -> Result<(), EntryFailure> {
    let response = client
        .get(url.as_str())
        .send()
        .map_err(|_| EntryFailure::Unreachable)?;
    classify_probe_status(response.status())
}

fn classify_probe_status(status: StatusCode) -> Result<(), EntryFailure> {
    if status.is_success()
        || status.is_redirection()
        || matches!(status, StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN)
    {
        return Ok(());
    }
    if status == StatusCode::SERVICE_UNAVAILABLE {
        return Err(EntryFailure::UpdateWindow);
    }
    Err(EntryFailure::Http)
}

fn unreachable_page(failure: EntryFailure) -> String {
    format!("index.html?reason={}#unreachable", failure.query_value())
}

/// Navigate to one of the bundled screens, whose origin differs per platform.
fn navigate_to_page(window: &WebviewWindow, page: &str) {
    let base = if cfg!(target_os = "android") {
        "http://tauri.localhost/"
    } else {
        "tauri://localhost/"
    };
    match Url::parse(&format!("{base}{page}")) {
        Ok(url) => {
            let _ = window.navigate(url);
        }
        Err(err) => log::error!("could not build the {page} URL: {err}"),
    }
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use std::cell::Cell;

    use objc2::rc::Retained;
    use objc2::runtime::{AnyObject, NSObject, NSObjectProtocol};
    use objc2::{define_class, msg_send, AnyThread, DeclaredClass};

    use super::set_allows_back_forward_navigation_gestures;

    struct FakeWebViewIvars {
        allows: Cell<bool>,
    }

    define_class!(
        #[unsafe(super(NSObject))]
        #[ivars = FakeWebViewIvars]
        struct FakeWebView;

        unsafe impl NSObjectProtocol for FakeWebView {}

        impl FakeWebView {
            #[unsafe(method(setAllowsBackForwardNavigationGestures:))]
            fn set_allows_back_forward_navigation_gestures(&self, enabled: bool) {
                self.ivars().allows.set(enabled);
            }

            #[unsafe(method(allowsBackForwardNavigationGestures))]
            fn allows_back_forward_navigation_gestures(&self) -> bool {
                self.ivars().allows.get()
            }
        }
    );

    impl FakeWebView {
        fn new() -> Retained<Self> {
            let this = Self::alloc().set_ivars(FakeWebViewIvars {
                allows: Cell::new(false),
            });
            unsafe { msg_send![super(this), init] }
        }
    }

    #[test]
    fn enables_back_forward_navigation_gestures_via_objc_setter() {
        let webview = FakeWebView::new();
        assert!(!webview.ivars().allows.get());

        let ptr = Retained::as_ptr(&webview) as *mut AnyObject;
        unsafe {
            set_allows_back_forward_navigation_gestures(ptr, true);
        }
        assert!(webview.ivars().allows.get());
        let allowed: bool = unsafe { msg_send![&*webview, allowsBackForwardNavigationGestures] };
        assert!(allowed);

        // Null pointer is a safe no-op.
        unsafe {
            set_allows_back_forward_navigation_gestures(std::ptr::null_mut(), true);
        }
    }
}
