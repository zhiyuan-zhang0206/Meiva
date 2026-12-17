# App entry and trust boundary

`settings.json` in the platform app-config directory is the persisted
non-credential configuration. `entryUrl` names the single origin (default
`http://127.0.0.1:18280`) that serves both console and gateway; `gatewayUrl` is
optional and otherwise equals the entry origin. `tailscaleHost` optionally names
the Tailscale route. `endpoint_candidates.rs` orders the routes to try: local
loopback (desktop only), then the Tailscale host on `:18280`, then the public
HTTPS domain; the first candidate whose `/healthz` answers wins. The reachability watchdog applies
this: when the configured entry stops answering it probes the other candidates in
order and moves the window to the first healthy one. That choice is held in memory
only (the navigation allow list follows it) and is dropped when settings change, so
the next launch tries the configured entry first.

On desktop, when `settings.json` still carries the uncustomized loopback default
(`18280`, or the legacy `3000`, without an explicit `gatewayUrl`), startup
inspects `$MEIVA_HOME/.env`: a gateway host (`MEIVA_MACHINE_SERVE_GATEWAY=true`)
resolves to `MEIVA_FRONTEND_HEALTHCHECK_URL` (default `http://localhost:18280/`)
with the same origin as gateway unless `MEIVA_GATEWAY_PORT` pins another port,
while an agent runner host (`MEIVA_MACHINE_SERVE_GATEWAY=false` with
`MEIVA_GATEWAY_URL`) uses that origin for both (a legacy `:8000` gateway maps to
the `:3000` console). Android starts on onboarding. The primary server field
gives an `http` host without a port the single-origin port, keeps `https`
default ports and any explicit custom port, and removes paths, queries, and
fragments. Desktop shares the one-field page but preserves its existing
arbitrary entry and gateway URLs for worktree clusters.

Tauri merges `src-tauri/Info.plist` into `Meiva.app/Contents/Info.plist`. Its
`NSAllowsArbitraryLoadsInWebContent` setting permits WKWebView to load the
HTTP console and reach its gateway over HTTP, including over the Tailscale
`100.64.0.0/10` range. ATS continues to apply to native `URLSession` requests.
Cross-origin `fetch` and `EventSource` still follow browser CORS rules. The
desktop app relies on operator-configured origins. Use HTTP on trusted private
networks and HTTPS for public targets. Android checks that HTTP endpoints
resolve only to loopback, link-local, private LAN, or `100.64.0.0/10` addresses.

The bundled onboarding page (in the device locale from the webview language) immediately changes to a 30-second
connecting state while saving. `app_save_settings` persists Android-normalized
settings, then defers the window change until the asynchronous IPC reply flushes.
Android refreshes the existing webview's prelude and navigates it rather than
destroying it; its navigation allowlist and page-load prelude resolve from live
settings so the new console origin and notification bridge see the saved
configuration. Desktop keeps its rebuild. A hidden Android page retains its
timeout recovery until it becomes visible. `window.rs` probes the console root
with a four-second HTTP GET rather than TCP, treats
2xx/3xx/401/403 as healthy, and sends a final `reason=unreachable|http|update-window`
query into the bundled failure screen within the retry budget.
A successful native probe establishes HTTP reachability. WKWebView can still
fail its own provisional navigation, which is outside this probe's visibility.

`src-tauri/src/window.rs` builds one webview, matches the native window
background color (`#F0F2F4` Moonlight White in light mode, `#292824` Coal Black
in dark mode) to the OS theme (updating on `WindowEvent::ThemeChanged` on
desktop) alongside `prefers-color-scheme` CSS tokens in `app-ui/index.html`, and
makes bounded HTTP probes of the gate while it connects. Native navigation
accepts only the exact gate
and gateway origins plus bundled Tauri assets. New-window links leave through
`src-tauri/src/external.rs`: local headed cluster Chrome first on supported Unix
desktops, then the system browser. Only HTTP(S), `mailto:`, and `tel:` may cross
that OS-opening boundary.

The bundled origin gets settings commands through `capabilities/local.json`.
The configured remote console gets a narrower runtime capability with no
credential-reading command. Desktop auto-login exchanges the local cluster
secret from `$MEIVA_HOME/.env` in native Rust. Android accepts an optional secret
only in the bundled form; after the first successful native login it encrypts
the value with Android Keystore and stores ciphertext in SharedPreferences. In
both cases the webview receives only the resulting HTTP-only session cookie;
401/403 falls back to the console login without retrying or clearing Android's
stored credential. Android loads that credential through an asynchronous native
plugin call into a process-local cache; a first window prelude may report
`autoLogin: false` while loading, but startup login uses the same loader and
does not block the Android main looper.

Parent node: [Meiva App](app.md).


## macOS conversation title bar

The non-fullscreen conversation shares its first row with the native window buttons.
Keeping the real buttons preserves close-to-tray, minimize and the system fullscreen
menu. The sidebar reserves their leading space; its restore button, maximized
context-panel bar, and compact-desktop context overlay header take that space into
account when they own the leading edge. Every attached desktop header bar can drag
the window while buttons, tabs, scrollbar tracks, links and other interactive
descendants keep their usual actions. Fullscreen uses the available row for content,
and both fullscreen transitions and WebKit back-forward cache restores re-synchronize
the native title bar style.

The shell and the served console update independently. Both opt into the overlay:
an older app, an older console, and bundled or sign-in screens retain their ordinary
layout. Only the configured console origin receives the macOS window permissions.
