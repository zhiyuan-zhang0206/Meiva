# Meiva App

## What it is

`ui/app/` is one Tauri 2 native host shell for macOS and Android. It bundles
only the small onboarding/retry/settings surface in `app-ui/`; the product UI
is always the remote gate-served [Next.js console](../../web/docs/web.md).
Across the three-layer UI architecture (**Core HTTP/SSE contracts** ↔ **Shared
Web Console (`ui/web`)** ↔ **Native Host Shell (`ui/app`)**), the shell owns
the native window and platform capabilities that a browser tab cannot supply,
and communicates with the web console through the single `window.__MEIVA_APP__`
bridge contract (`ui/web/src/components/app/bridge.ts`).

## Entry and trust boundary

Address normalization, the 30-second connecting probe, Keystore/env auto-login,
and the scoped remote IPC capability live in their own node:
[App entry and trust boundary](entry-and-trust.md).

## Desktop

`src-tauri/src/desktop.rs` provides one-instance behavior, tray open/quit,
close-to-tray (closing hides the window; the tray icon brings it back, and on
macOS so does the Dock icon or opening the app again), launch-at-login, and
Tauri updater checks. On macOS the bundle
ships a macOS 26+ Icon Composer adaptive app icon (`src-tauri/icons/AppIcon.icon/`,
pure white `#FFFFFF` Light / Coal Black `#292824` Dark plates with the `#ED8755`
brand `M`) compiled into `Contents/Resources/Assets.car` by `macos/bundle_icons.py`
alongside a white-plate `src-tauri/icons/icon.icns` fallback for older macOS and
DMG views; the macOS menu bar tray explicitly loads the monochrome template
`src-tauri/icons/tray-template.png` with `icon_as_template(true)` so macOS renders
it white on dark menu bars and dark on light menu bars. Other desktop platforms
keep the transparent `src-tauri/icons/*.png` monogram, while Android launcher
icons live in `android/res/` and are installed by `android/apply_overlay.py`.
System notifications on macOS go through
`src-tauri/src/notify/macos.rs` (`UNUserNotificationCenter`; see
[notifications](notifications.md)). Auto-login reads the host's unified
`<host_home>/meiva.token`, performs the
login outside web content, and opens the console after its native cookie store
receives the session. It runs again when a running console loses its session; see
[App entry and trust boundary](entry-and-trust.md).
The host-home resolver (`src-tauri/src/host_home.rs`) is shared with the
external-link cluster-Chrome lookup and consumes the shared host-home fixture.
The app's cross-language wire contracts (address normalization, Android update
manifest, release record, browser-MCP socket path/line protocol and Tauri IPC
payloads) are pinned by checked-in fixtures listed in
[App entry and trust boundary](entry-and-trust.md#shared-app-wire-fixtures).

## Android

Android provides Keystore-backed auto-login and native notifications from the
authenticated console's host snapshots. The Android overlay installs Kotlin
plugins for the Keystore, the WebView cookie store, rendering and opening
notifications, and APK update verification. `MeivaClickPlugin` uses Android's
tagged notifications and gives each tap intent a distinct URI with the exact
`{tag, agent}` payload. The console consumes the pending click independently
of its snapshot request. See [App notification delivery](notifications.md).
The platform requests notification permission at startup. Rust calls the Android
plugins asynchronously so the main looper can service each call.

System bars and how the shell integrates with the console through the host
bridge are their own node:
[Android shell chrome](android-shell-chrome.md).

## Android updates

The manifest-driven update path — build-number ordering, digest and signer
verification, the installer hand-off, and both entry points — has its own node:
[Android updates](android-updates.md).

## Diagnostics

`src-tauri/src/logging.rs` receives the native code's log records and those of its
dependencies. To see why the app did not sign in, open a window, notify or update, read:

| Platform | Where |
|---|---|
| macOS | `~/Library/Logs/com.meiva.app/meiva-app.log` |
| Linux | `~/.local/share/com.meiva.app/logs/meiva-app.log` |
| Android | `adb logcat -s RustStdoutStderr` |

A line holds the UTC time, the level, the module and the message. Released builds log
`Info` and above. A debug build adds the app's own `Debug` records and copies every line
to stderr. Dependencies never log below `Info`, because HTTP clients can log the bytes of
their requests there.

On desktop, a file that would pass 2 MiB becomes `meiva-app.log.1` and replaces the one
before it, so the log takes at most 4 MiB. The app writes a few lines of about 150 bytes
per launch or failure, so 2 MiB holds months of use and is still small enough to attach to
a bug report. Android's system buffer bounds its own size. A line that cannot be written
is dropped, and the next one tries the file again; logging never stops the app.

No record holds an access token, a session cookie, an `Authorization` header or the
address of an external link. Errors that may quote one are logged without their text. The
console's own messages stay in the webview and are not part of this log.

## Build and release

`Cargo.toml` is version `1.0.0` and mirrors the product version in
`pyproject.toml` (the release-surface guard `tests/ci/test_version_pins.py`
keeps the two equal); release tags (`app-v*`, `android-v*`) must match it
exactly — the release workflows fail on mismatch — so a release starts by
bumping `pyproject.toml` and its `Cargo.toml` mirror.
`.github/workflows/ci-app.yml` path-filters Rust format/clippy, macOS `macos-26`
app bundle and adaptive-icon smoke verification, Android-target checking, and
overlay/manifest tests.
`release-app.yml` builds on `macos-26` (Xcode 26+), compiles `AppIcon.icon` into
`Assets.car`, verifies ATS transport security, `Assets.car`, `CFBundleIconName`,
and `dark` appearance entries in `Meiva.app`, and uploads the universal macOS DMG,
updater archive and signature.
`release-android.yml` uploads the signed APK and returns its verified build identity.
Manual dispatches build artifacts for inspection. Standalone tag pushes publish
platform milestones with `--latest=false`.

A person releases the apps by dispatching `release-client.yml`. It packages a platform when
`ui/app` on `main` differs from the commit that platform's published manifest names, then
publishes both platforms on one `client-v<version>` release.

Both updaters fetch their manifests through GitHub's `/releases/latest/download/`
URLs. macOS reads `latest.json` and Android reads `android-latest.json`. Each
manifest points to a binary on the same `client-v<version>` release using its
versioned download URL.

When the release rebuilds either platform, it stages all six assets. For a skipped
platform, it reuses the exact binaries from the current release and regenerates
the manifest with their original build identity and the new release's asset URL.
If Latest has no manifest for a platform, the release rebuilds that platform.

The release checks macOS SemVer and Android versionCode against the advertised
builds and checks that the client tag advances GitHub Latest. Android gets the
code `1_000_000 + <commit count of the built commit>` through a Tauri config overlay, and the
version name adds the same count to the crate's patch number. The build
reads the code and version name back from the APK with `aapt2`.

The publisher verifies the existing client tag before creating a draft. Once it
has the release ID and upload URL, it addresses that draft directly for uploads
and publication. It checks all six GitHub SHA-256 digests and publishes the
draft as Latest in one operation. Published client tags are write-once in the
workflow. Rerun a failed publication job to resume a draft with matching assets
from the same build.

Notification delivery on both platforms is its own node:
[notifications](notifications.md).

## Limits

Android notification polling runs in the webview without a persistent foreground
service; notifications while the app is suspended appear from the next snapshot
poll when the app resumes, while instant closed-app push delivery would require
an external push service and is out of scope. An update always ends at the system installer's
confirmation: the app can only prepare and verify the file. Android cleartext CIDR enforcement is an
application-time DNS check because the platform XML supports domain names, not
network prefixes.

## Key paths

- `src-tauri/src/` — Rust lifecycle, settings, ACL, navigation, platform wiring
- `src-tauri/tests/fixtures/` — shared Tauri IPC payload fixture
- `src-tauri/scripts/` — scripts injected into the remote console
- `app-ui/index.html` — bundled onboarding/retry/settings UI
- `android/` — Kotlin/XML/ProGuard Keystore, cookie, click, and update overlay plus deterministic patcher
- `macos/bundle_icons.py` — Xcode 26+ `actool` compiler and `assetutil` bundle verifier for `AppIcon.icon`
- [README](../README.md) — local build and signing commands
- [Future distribution work](../../../future/ui-app.md) — remaining external work
