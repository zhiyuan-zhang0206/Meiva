//! The main window: what it loads, what it may navigate to, and what happens
//! when the gate is not there.
//!
//! The app owns exactly one window: created when absent and reused from then on.
//! It cannot be replaced in place. `destroy()` only queues the removal, so a
//! rebuild under the same label fails, and on Android it breaks the IPC channel.

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use reqwest::blocking::Client;
use reqwest::redirect::Policy;
use reqwest::StatusCode;
use tauri::{AppHandle, Manager, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

use crate::autologin::LoginError;
use crate::commands::AppConfig;
use crate::external;
use crate::origins::{self, Endpoints};
use crate::settings::Settings;
use crate::state::AppState;

pub const MAIN_WINDOW: &str = "main";

/// HTTP answers matter here: TCP can accept then leave a webview hanging.
const PROBE_TIMEOUT: Duration = Duration::from_secs(4);

/// Bundled screens, addressed by fragment on the app's own `index.html`.
const SETUP_PAGE: &str = "index.html#setup";
const CONNECTING_PAGE: &str = "index.html#connecting";

/// Open the app at its configured address or show setup on first run.
pub fn open_entry(app: &AppHandle) {
    open_saved_entry(app, false);
}

pub fn open_saved_entry(app: &AppHandle, reuse_session: bool) {
    let state = app.state::<AppState>();
    let attempt = state.begin_attempt();
    let settings = state.settings();
    let endpoints = origins::resolve_checked(&settings, cfg!(target_os = "android"));
    let screen = if endpoints.is_some() {
        CONNECTING_PAGE
    } else {
        SETUP_PAGE
    };
    let window = match app.get_webview_window(MAIN_WINDOW) {
        Some(window) => {
            navigate_to_page(&window, screen, &[]);
            window
        }
        None => match build(app, WebviewUrl::App(screen.into())) {
            Ok(window) => {
                #[cfg(desktop)]
                crate::desktop::attach_window_behavior(&window);
                window
            }
            Err(err) => {
                log::error!("could not create the main window: {err}");
                return;
            }
        },
    };
    if let Some(endpoints) = endpoints {
        connect_entry(
            app.clone(),
            window,
            attempt,
            settings,
            endpoints,
            reuse_session,
        );
    }
}

fn connect_entry(
    app: AppHandle,
    window: WebviewWindow,
    attempt: u64,
    settings: Settings,
    primary: Endpoints,
    reuse_session: bool,
) {
    tauri::async_runtime::spawn(async move {
        let probe_settings = settings.clone();
        let available = tauri::async_runtime::spawn_blocking(move || {
            let mut fallbacks = crate::origins::endpoint_candidates::fallback_candidates(
                &probe_settings,
                &primary.entry,
                cfg!(desktop),
            );
            if cfg!(target_os = "android") {
                fallbacks.retain(origins::is_private_host);
            }
            let failure_page = FailurePage::of(&primary, &fallbacks, cfg!(desktop));
            choose_route(primary, &fallbacks, reuse_session)
                .map_err(|failure| failure_page.url(failure))
        })
        .await
        .unwrap_or_else(|_| Err(FailurePage::Unreachable.url(EntryFailure::Http)));
        let state = app.state::<AppState>();
        if !state.is_current_attempt(attempt) {
            return;
        }
        let Route { entry, login } = match available {
            Ok(route) => route,
            Err(page) => {
                navigate_to_page(&window, &page, &[]);
                return;
            }
        };
        if login {
            // The console opens either way. It waits for a host that is still starting, and its login
            // page is what a rejected token falls back to.
            if let Err(err) = login_at_entry(&app, &window, attempt, &settings, &entry).await {
                log::warn!("auto-login: {}", err.message());
            }
        }
        if !state.is_current_attempt(attempt) {
            return;
        }
        state.adopt_failover(entry.clone());
        grant_remote_ipc(&app, &entry.entry);
        if let Err(err) = window.navigate(entry.entry) {
            log::error!("could not open the console: {err}");
            navigate_to_page(
                &window,
                &FailurePage::Unreachable.url(EntryFailure::Http),
                &[],
            );
        }
    });
}

/// Sign the console back in after its session ended, as `scripts/sign-in.js` asks for. `false` means
/// no login was due, or a retry or a save has since replaced the page that asked.
pub async fn sign_in_again(app: &AppHandle, window: &WebviewWindow) -> Result<bool, LoginError> {
    let state = app.state::<AppState>();
    let attempt = state.current_attempt();
    let Some(entry) = state.entry_to_sign_in() else {
        return Ok(false);
    };
    let result = login_at_entry(app, window, attempt, &state.settings(), &entry).await;
    if !state.is_current_attempt(attempt) {
        return Ok(false);
    }
    result
}

/// Present this device's access token at `entry` during `attempt`. `false` means there is no token to present.
async fn login_at_entry(
    app: &AppHandle,
    window: &WebviewWindow,
    attempt: u64,
    settings: &Settings,
    entry: &Endpoints,
) -> Result<bool, LoginError> {
    #[cfg(target_os = "android")]
    let result = {
        let _ = (window, settings);
        match crate::android::load_stored_secret(app).await {
            Some(token) => crate::autologin::login(app, entry, &token).await,
            None => return Ok(false),
        }
    };
    #[cfg(desktop)]
    let result = {
        if !settings.auto_login {
            return Ok(false);
        }
        let window = window.clone();
        let entry = entry.clone();
        let login = tauri::async_runtime::spawn_blocking(move || {
            crate::autologin::local_token()
                .map(|token| crate::autologin::login(&window, &entry, &token))
        });
        match login.await {
            Ok(Some(result)) => result,
            Ok(None) => return Ok(false),
            Err(err) => Err(LoginError::Failed(format!(
                "native login task failed: {err}"
            ))),
        }
    };
    if matches!(result, Ok(()) | Err(LoginError::Rejected)) {
        app.state::<AppState>().note_token_answer(attempt);
    }
    result.map(|()| true)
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
        .initialization_script(include_str!("../scripts/sign-in.js"))
        // Same-window navigation resolves its allowlist from live settings, so
        // Android's in-place post-save navigation reaches the new gate. Other
        // URLs are cancelled here and handed to the external opener.
        .on_navigation(move |url| {
            let allowed = navigation_handle.state::<AppState>().endpoints();
            if origins::is_allowed_nav(url, allowed.as_ref()) {
                return true;
            }
            let _ = external::open_external(&navigation_handle, url.as_str());
            false
        })
        .on_page_load(move |window, _payload| {
            #[cfg(target_os = "macos")]
            if _payload.event() == tauri::webview::PageLoadEvent::Started {
                // The new document has reported no bar yet, and a bundled screen never will.
                crate::window_buttons::set_bar(&window, None);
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
            // Never changed afterwards: a style change keeps the content's size, so it moves the
            // window's top edge, and one made in full screen leaves the window shorter.
            .title_bar_style(tauri::TitleBarStyle::Overlay)
            .initialization_script(include_str!("../scripts/macos-titlebar.js"));
    }

    #[cfg(target_os = "android")]
    {
        builder = builder.initialization_script(include_str!("../scripts/update-check.js"));
    }

    let window = builder.build()?;
    #[cfg(target_os = "macos")]
    {
        enable_back_forward_navigation_gestures(&window);
        crate::window_buttons::follow(&window);
    }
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
/// ask for the native login at the configured address, and render native
/// notifications, but it cannot read local credentials or persist a new server
/// address.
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
    "allow-app-sign-in",
    "allow-app-set-titlebar-height",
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
pub fn open_settings(app: &AppHandle, unavailable_hosts: &[String]) {
    match app.get_webview_window(MAIN_WINDOW) {
        Some(window) => {
            // A connection still in flight must not pull the user off this screen.
            app.state::<AppState>().begin_attempt();
            let query: Vec<_> = unavailable_hosts
                .iter()
                .map(|host| ("unavailable-host", host.as_str()))
                .collect();
            navigate_to_page(&window, SETUP_PAGE, &query);
        }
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
}

/// The origin the window opens, and whether the native login may present this device's access
/// token there.
#[derive(Debug, PartialEq, Eq)]
struct Route {
    entry: Endpoints,
    login: bool,
}

/// Choose the primary when it answers, else the first fallback that does.
fn choose_route(
    primary: Endpoints,
    fallbacks: &[Url],
    reuse_session: bool,
) -> Result<Route, EntryFailure> {
    let client = Client::builder()
        .timeout(PROBE_TIMEOUT)
        .redirect(Policy::none())
        .build()
        .map_err(|_| EntryFailure::Http)?;
    let entry = match probe_entry(&client, &primary.entry) {
        Ok(()) => primary.clone(),
        Err(failure) => crate::origins::endpoint_candidates::select_reachable(
            fallbacks,
            crate::origins::endpoint_candidates::probe_login_page,
        )
        .map(|entry| Endpoints { entry })
        .ok_or(failure)?,
    };
    // The token belongs to the address the user configured. A fallback shows its own login page.
    let login = !reuse_session && entry == primary;
    Ok(Route { entry, login })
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

/// The bundled screen a failed connection opens.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum FailurePage {
    /// Only this computer could answer, so the user may have to name another one.
    LocalHostDown,
    Unreachable,
}

impl FailurePage {
    fn of(primary: &Endpoints, fallbacks: &[Url], desktop: bool) -> Self {
        let local = |url: &Url| origins::is_loopback(url);
        if desktop && local(&primary.entry) && fallbacks.iter().all(local) {
            Self::LocalHostDown
        } else {
            Self::Unreachable
        }
    }

    fn url(self, failure: EntryFailure) -> String {
        match (self, failure) {
            (Self::LocalHostDown, EntryFailure::Unreachable) => {
                "index.html?reason=local-host-down#setup".to_string()
            }
            _ => format!("index.html?reason={}#unreachable", failure.query_value()),
        }
    }
}

/// Load one of the bundled screens as a new document.
fn navigate_to_page(window: &WebviewWindow, page: &str, query: &[(&str, &str)]) {
    static LOADS: AtomicU64 = AtomicU64::new(0);
    match screen_url(page, LOADS.fetch_add(1, Ordering::Relaxed), query) {
        Ok(url) => {
            if let Err(err) = window.navigate(url) {
                log::error!("could not open {page}: {err}");
            }
        }
        Err(err) => log::error!("could not build the {page} URL: {err}"),
    }
}

/// The address of a bundled screen, whose origin differs per platform. `load` goes into the query:
/// a webview treats an address that differs only in its fragment as the same document, and the
/// screen would keep the settings and controls it was left with.
fn screen_url(
    page: &str,
    load: u64,
    query: &[(&str, &str)],
) -> Result<Url, <Url as std::str::FromStr>::Err> {
    let base = if cfg!(target_os = "android") {
        "http://tauri.localhost/"
    } else {
        "tauri://localhost/"
    };
    let mut url = Url::parse(&format!("{base}{page}"))?;
    url.query_pairs_mut()
        .append_pair("load", &load.to_string())
        .extend_pairs(query.iter().copied());
    Ok(url)
}

#[cfg(test)]
mod route_tests {
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    use tauri::Url;

    use super::{choose_route, screen_url, EntryFailure, FailurePage, Route};
    use crate::origins::Endpoints;

    const TOKEN: &str = "fixture-access-token-aaaaaaaaaaaaaaaaaaaa";
    const OK: &str = "200 OK";

    /// A local server that keeps every request it receives. `answer` maps a path to a status
    /// line and extra headers.
    struct Recorder {
        origin: Url,
        requests: Arc<Mutex<Vec<String>>>,
    }

    impl Recorder {
        fn start(answer: impl Fn(&str) -> (&'static str, String) + Send + 'static) -> Self {
            let listener = TcpListener::bind("127.0.0.1:0").expect("bind test server");
            let address = listener.local_addr().expect("test server address");
            let requests = Arc::new(Mutex::new(Vec::new()));
            let seen = Arc::clone(&requests);
            std::thread::spawn(move || {
                for stream in listener.incoming() {
                    let mut stream = stream.expect("accept request");
                    stream
                        .set_read_timeout(Some(Duration::from_secs(5)))
                        .expect("set read timeout");
                    let mut raw = Vec::new();
                    let mut buf = [0u8; 1024];
                    while !raw.windows(4).any(|window| window == b"\r\n\r\n") {
                        match stream.read(&mut buf).expect("read request") {
                            0 => break,
                            read => raw.extend_from_slice(&buf[..read]),
                        }
                    }
                    let request = String::from_utf8(raw).expect("request is UTF-8");
                    let path = request.split(' ').nth(1).unwrap_or("/").to_string();
                    seen.lock().expect("requests lock").push(request);
                    let (status, headers) = answer(&path);
                    let _ = write!(
                        stream,
                        "HTTP/1.1 {status}\r\n{headers}Content-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
            });
            Self {
                origin: Url::parse(&format!("http://{address}/")).expect("test origin"),
                requests,
            }
        }

        fn console() -> Self {
            Self::start(|path| match path {
                "/api/auth/login" => (OK, "Set-Cookie: session=value; Path=/api\r\n".into()),
                _ => (OK, String::new()),
            })
        }

        fn entry(&self) -> Endpoints {
            Endpoints {
                entry: self.origin.clone(),
            }
        }

        fn requests(&self) -> Vec<String> {
            self.requests.lock().expect("requests lock").clone()
        }

        fn received_token(&self) -> bool {
            self.requests()
                .iter()
                .any(|request| request.contains(TOKEN))
        }
    }

    /// What the window does with a route: one login when the route allows it.
    fn open(primary: Endpoints, fallbacks: &[Url]) -> Result<Route, EntryFailure> {
        let route = choose_route(primary, fallbacks, false)?;
        if route.login {
            crate::autologin::session_cookie(&route.entry, TOKEN).expect("login");
        }
        Ok(route)
    }

    fn unreachable() -> Endpoints {
        Endpoints {
            entry: Url::parse("http://127.0.0.1:1/").expect("url"),
        }
    }

    #[test]
    fn a_fallback_never_receives_the_access_token() {
        let updating = Recorder::start(|_| ("503 Service Unavailable", String::new()));
        for primary in [unreachable(), updating.entry()] {
            let fallback = Recorder::console();
            let route = open(primary, std::slice::from_ref(&fallback.origin)).expect("route");
            assert_eq!(route.entry, fallback.entry());
            assert!(!fallback.received_token(), "{:#?}", fallback.requests());
        }
    }

    #[test]
    fn the_configured_address_receives_the_access_token() {
        let primary = Recorder::console();
        let fallback = Recorder::console();
        let route = open(primary.entry(), std::slice::from_ref(&fallback.origin)).expect("route");
        assert_eq!(route.entry, primary.entry());
        assert!(primary.received_token());
        assert_eq!(fallback.requests(), Vec::<String>::new());
    }

    #[test]
    fn setup_opens_only_when_nothing_but_this_computer_was_tried() {
        let url = |raw: &str| Url::parse(raw).expect("url");
        let local = Endpoints {
            entry: url("http://127.0.0.1:8290/"),
        };
        let legacy = Endpoints {
            entry: url("http://localhost:3000/"),
        };
        let remote = Endpoints {
            entry: url("http://10.0.0.9:8290/"),
        };
        let page = |primary: &Endpoints, fallbacks: &[Url], desktop| {
            FailurePage::of(primary, fallbacks, desktop).url(EntryFailure::Unreachable)
        };
        let setup = "index.html?reason=local-host-down#setup";
        let failed = "index.html?reason=unreachable#unreachable";
        assert_eq!(page(&local, &[], true), setup);
        assert_eq!(
            page(&legacy, std::slice::from_ref(&local.entry), true),
            setup
        );
        assert_eq!(
            page(&local, std::slice::from_ref(&remote.entry), true),
            failed
        );
        assert_eq!(
            page(&remote, std::slice::from_ref(&local.entry), true),
            failed
        );
        assert_eq!(page(&local, &[], false), failed);
        assert_eq!(
            FailurePage::of(&local, &[], true).url(EntryFailure::UpdateWindow),
            "index.html?reason=update-window#unreachable"
        );
    }

    #[test]
    fn each_bundled_screen_loads_as_a_new_document() {
        let document = |page: &str, load| {
            let mut url = screen_url(page, load, &[]).expect("screen URL");
            url.set_fragment(None);
            url
        };
        assert_ne!(
            document("index.html#connecting", 0),
            document("index.html#setup", 1)
        );
        let failed = screen_url("index.html?reason=http#unreachable", 2, &[]).expect("screen URL");
        assert_eq!(failed.fragment(), Some("unreachable"));
        assert!(failed
            .query_pairs()
            .any(|(key, value)| key == "reason" && value == "http"));
    }

    #[test]
    fn settings_url_preserves_each_host_name() {
        let url = screen_url(
            super::SETUP_PAGE,
            1,
            &[
                ("unavailable-host", "macbook-air"),
                ("unavailable-host", "office&lab"),
            ],
        )
        .expect("settings URL");
        assert_eq!(url.fragment(), Some("setup"));
        assert_eq!(
            url.query_pairs().into_owned().collect::<Vec<_>>(),
            [
                ("load".into(), "1".into()),
                ("unavailable-host".into(), "macbook-air".into()),
                ("unavailable-host".into(), "office&lab".into()),
            ],
        );
    }

    #[test]
    fn a_reused_session_needs_no_login() {
        let primary = Recorder::console();
        let route = choose_route(primary.entry(), &[], true).expect("route");
        assert!(!route.login);
    }

    #[test]
    fn a_fallback_that_redirects_to_a_login_page_is_unavailable() {
        let login_page = Recorder::console();
        let location = format!("Location: {}\r\n", login_page.origin);
        let guarded = Recorder::start(move |_| ("302 Found", location.clone()));
        let route = open(unreachable(), std::slice::from_ref(&guarded.origin));
        assert_eq!(route, Err(EntryFailure::Unreachable));
        assert_eq!(login_page.requests(), Vec::<String>::new());
        assert!(!guarded.received_token());
    }
}
