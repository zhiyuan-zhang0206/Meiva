# App entry and trust boundary

`settings.json` in the platform app-config directory is the persisted
non-credential configuration. `entryUrl` names the single origin (default
`http://127.0.0.1:8290` from the host deploy owner's default web server port) that
serves the console, authentication, API, and SSE. `backupUrls` lists the
addresses to try when it does not answer.
`origins/endpoint_candidates.rs` orders those routes: local loopback (desktop only), then
the backup addresses as the user listed them. The app has no built-in remote
address, and the console page never receives the list. The first candidate whose `/login` answers with a 2xx itself wins. A
redirect counts as unavailable. The deployment facts
(default web server port and default entry) and the address
normalization cases come from the shared fixture
`meiva_meta_harness/host_deploy/tests/fixtures/app_origins.json`, owned by the
host deploy owner and embedded by `src-tauri/src/origins/app_origins.rs`. The app chooses when it
connects: at launch, on Retry and after a settings change. When the configured entry
does not answer it probes the other candidates in order and opens the first healthy one.
Nothing watches the entry afterwards; a console that loses its Host says so and reconnects
to the same address. The choice is held in memory only (the navigation allow list follows
it) and is dropped when settings change, so the next launch tries the configured entry first.

Both platforms use one address normalization on save and on resolve: a bare
host or `http` URL without a port gets the deploy web server port (`8290` by
default), `https` without a port keeps the scheme default, any explicit custom
port is kept, and credentials, paths, queries and fragments are dropped.
Worktree clusters therefore use an explicit `host:port` origin, without a path.
The onboarding page submits the address once. The native settings command normalizes it
and opens the resulting entry.

Tauri merges `src-tauri/Info.plist` into `Meiva.app/Contents/Info.plist`. Its
`NSAllowsArbitraryLoadsInWebContent` setting permits WKWebView to load the
HTTP console and reach its API over HTTP, including over the Tailscale
`100.64.0.0/10` range. ATS continues to apply to native `URLSession` requests.
Cross-origin `fetch` still follows browser CORS rules. The
desktop app relies on user-configured origins. Use HTTP on trusted private
networks and HTTPS for public targets. Android checks that HTTP endpoints
resolve only to loopback, link-local, private LAN, or `100.64.0.0/10` addresses.
The notification bridge reads `/api/notifications` on the console page origin
through the same-origin session gate.

The onboarding page shows Connecting while the native settings command runs.
Android checks a submitted token and stores it in Keystore after native login
succeeds. Rust saves the normalized settings and opens the console once when
the connection is ready. Both platforms keep their one window: every entry
attempt loads the bundled Connecting screen in it, then the console, and only the
newest attempt may move the window. Each bundled screen loads as a new document,
so it reads the current settings. The primary HTTP probe takes at most four seconds, followed by bounded
alternate-route probes. A failure opens the bundled screen with the reason,
every address that was tried, and a Retry button for another attempt. When a
desktop app tried only this computer, it opens the onboarding page instead and
says that Meiva is not running here.
A successful native probe establishes HTTP reachability. WKWebView can still
fail its own provisional navigation, which is outside this probe's visibility.

`src-tauri/src/window.rs` builds one webview, matches the native window
background color (`#F0F2F4` Moonlight White in light mode, `#292824` Coal Black
in dark mode) to the OS theme (updating on `WindowEvent::ThemeChanged` on
desktop) alongside `prefers-color-scheme` CSS tokens in `app-ui/index.html`, and
makes bounded HTTP probes of the entry while it connects. Native navigation
accepts only the exact entry and gateway origins plus bundled Tauri assets.
New-window links leave through `src-tauri/src/external.rs`: local headed
cluster Chrome first on supported Unix desktops, then the system browser. Only HTTP(S), `mailto:`, and `tel:` may cross
that OS-opening boundary. Cluster Chrome is located through the shared host-home
resolver (`src-tauri/src/host_home.rs`, `MEIVA_NODE_HOME` else
`~/.meiva/host`, parity-tested against `meiva_meta_harness/host/tests/fixtures/host_home_cases.json`):
`<host_home>/run/chrome-mcp.<port>.sock`, or the deterministic
`/tmp/meiva-mcp-<uid>/chrome-<port>-<digest>.sock` fallback for long homes,
where `<digest>` is the first 12 hex digits of the SHA-256 of the resolved host
home. The path cases and the request/response line protocol are shared fixtures
with the Python owners (`base/paths/tests/fixtures/chrome_mcp_socket_cases.json`,
`meiva_meta_harness/desktop/browser/tests/browser_mcp_daemon/fixtures/browser_mcp_protocol.json`).

The bundled origin gets settings commands through `capabilities/local.json`.
The configured remote console gets a narrower runtime capability with no
credential-reading command; `app_sign_in` tells it only whether a login happened. Desktop auto-login reads the host's unified
`<host_home>/meiva.token` (in `MEIVA_NODE_HOME`, default `~/.meiva/host`, resolved
by the canonical
host-home owner) in native Rust. It requires an absolute regular non-symlink
file inside the host home, owned by the user with no group or other permission
bits, at most 1 KiB, holding a 32–256 character URL-safe token; a missing,
unreadable or malformed file is refused with an error log and the value is never
logged. Auto-login runs only when the configured `entryUrl` itself opens: an
alternate route never receives the token and shows the console login instead.
The native request presents the token as a Bearer header to
`POST /api/auth/login` with the console origin in `X-Meiva-Browser-Origin` and
`Origin`. Android accepts an optional access token
only in the bundled form; after the first successful native login it encrypts
the value with Android Keystore and stores ciphertext in SharedPreferences. In
both cases the webview receives only the resulting HTTP-only session cookie. Android loads that token through an asynchronous native
plugin call into a process-local cache; a first window prelude may report
`autoLogin: false` while loading, but startup login uses the same loader and
does not block the Android main looper.

A login that gets no answer about the token (a transport failure or a 5xx, as while the
gateway restarts) is retried up to three times, after 0.5, 1 and 2 seconds. The login and
its retries share one ten-second limit. A 401, a 403 or an unusable reply is never retried
and does not clear Android's stored token. After a failed login the console opens anyway:
it waits for a host that is still starting, and its login page is the fallback.

The app signs the console in again when its session ends. The console moves to `/login`
within the same document, which native navigation hooks do not see, so the injected
`src-tauri/scripts/sign-in.js` watches the page's history and calls `app_sign_in` once per
arrival there. The command runs the same native login, with the same retries, and the
script reloads the page after a success; the login page then returns to the conversation
it came from. The same arrival recovers a launch whose retries ran out before the host was
ready. The login page stays for the user when the login fails, when the device has no token,
when desktop auto-login is off, or when a backup address is open. It also stays when the
gateway accepted or rejected the token less than a minute ago, which keeps a rejected token
or a cookie that does not stick from looping. Saving the settings forgets that answer.

Parent node: [Meiva App](app.md).

## Shared app wire fixtures

The desktop shell keeps its cross-language contracts pinned to the owning Python
or Rust source through checked-in fixtures:

- `meiva_meta_harness/host_deploy/tests/fixtures/app_origins.json` — default
  browser port, default entry and address normalization cases from
  the host deploy owner; consumed by `origins/mod.rs`, `settings.rs`,
  `origins/endpoint_candidates.rs` and the onboarding page rule.
- `scripts/codegen/tests/fixtures/android_update_manifest.json` — producer and
  rejection cases from `build_android_release.py`; consumed by `update/mod.rs`.
- `meiva_meta_harness/host/tests/fixtures/release_record_cases.json` — release
  record cases from `loaded_commit.ReleaseRecord`; consumed by the stdlib-only
  `meiva_meta_harness/entrypoints/web_entry.py` reader.
- `base/paths/tests/fixtures/chrome_mcp_socket_cases.json` and
  `meiva_meta_harness/desktop/browser/tests/browser_mcp_daemon/fixtures/browser_mcp_protocol.json` — browser
  MCP socket paths and line protocol; consumed by `external.rs` and the Python
  protocol/route tests.
- `src-tauri/tests/fixtures/app_ipc_payloads.json` — `AppConfig`,
  `SetupConfig`, `SettingsPatch`, update command results and the update prompt; consumed by
  `commands.rs`, the `update-check.js` Node harness and the web bridge test.


## macOS conversation title bar

The non-fullscreen conversation shares its first row with the native window buttons.
Keeping the real buttons preserves close-to-tray, minimize and the system fullscreen
menu. The sidebar reserves their leading space; its restore button, maximized
context-panel bar, and compact-desktop context overlay header take that space into
account when they own the leading edge. Every attached desktop header bar can drag
the window while buttons, tabs, scrollbar tracks, links and other interactive
descendants keep their usual actions. Full screen gives the row's leading space back
to content.

The window is built with the title bar over the page and keeps that style: a style
change keeps the content's size, so it would move the window's top edge, and one made
in full screen would leave the window shorter. A page with no such header (the bundled
screens, sign-in) gets a clear drag strip as tall as a native title bar from the
injected script. The strip covers the page's own content there, so bundled screens keep
that height clear.

The buttons are centred in that row. The injected script reports the height of the
header it was given (`app_set_titlebar_height`), so the served console alone decides
how tall the bar is; `src-tauri/src/window_buttons.rs` places the buttons and, since
AppKit lays the title bar out again for reasons of its own, places them again whenever
the frame of a button or of its holders changes. A screen that reports no bar keeps them
where a native title bar has them.

The shell and the served console update independently. An older app keeps its native
title bar; under an older console the window has the drag strip. The macOS window
permissions go to the configured console origin, and the drag permission alone to the
bundled screens.
