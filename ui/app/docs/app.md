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
close-to-tray, launch-at-login, and Tauri updater checks. On macOS the bundle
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
`src-tauri/src/macos_notify.rs` (`UNUserNotificationCenter`; see
[notifications](notifications.md)). Auto-login reads the
local cluster secret from the host credentials file named by `host.json`
`credentials_file`, performs the gateway login outside web content, and reloads
after its native cookie store receives the session.

## Android

Android provides Keystore-backed auto-login and event-driven local
notifications — notifications appear only when an actual agent notification
event arrives (or is caught up on resume/reconnect), never as a permanent
foreground-service notification. A generated Tauri Gradle project is patched at
build time by `android/apply_overlay.py`; the checked-in Kotlin plugins provide
the Android-Keystore secret bridge, CookieManager session-cookie injection,
notification-click capture, and APK update verification.
`MeivaClickPlugin` captures a notification tap so the bridge can open the
delivery's notice route (or `/` fallback): after its SSE opens, the
bridge consumes the per-tap flag once and navigates the same window.
The overlay also keeps the JNI-named
Tauri plugin classes and reflectively discovered commands through release
minification. The injected SSE bridge listens to `/api/system` on the remote
console origin and renders the delivered `notification` events; it decides
nothing itself (see below). Notification IPC also rechecks persisted consent
natively. The bridge starts from a fresh prelude or waits once for its
`meiva-app-config` event. All Android plugin calls leave the main looper before waiting for
their JNI response; direct synchronous mobile-plugin calls would deadlock it.

System bars and how the shell integrates with the console through the host
bridge are their own node:
[Android shell chrome](android-shell-chrome.md).

## Android updates

The manifest-driven update path — build-number ordering, digest and signer
verification, the installer hand-off, and both entry points — has its own node:
[Android updates](android-updates.md).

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

Both updaters fetch their manifests through GitHub's `/releases/latest/download/`
URLs. macOS reads `latest.json` and Android reads `android-latest.json`. Each
manifest points to a binary on the same `client-v<version>` release using its
versioned download URL.

When the train rebuilds either platform, it stages all six assets. For a skipped
platform, it reuses the exact binaries from the current release and regenerates
the manifest with their original build identity and the new release's asset URL.
During migration, a missing manifest in Latest can use its old updater feed as a
baseline. If neither source has that platform's manifest, the train rebuilds it.

The train checks macOS SemVer and Android versionCode against the advertised
builds and checks that the client tag advances GitHub Latest. Android gets the
code `1_000_000 + github.run_number` through a Tauri config overlay. The build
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

Android notification SSE and catch-up run in the webview without a persistent
foreground service; notifications while the app is suspended are caught up via
`GET /api/notifications?after_id=<cursor>` when the app resumes, while instant
closed-app push delivery would require an external push service and is out of
scope. An update always ends at the system installer's
confirmation: the app can only prepare and verify the file. Android cleartext CIDR enforcement is an
application-time DNS check because the platform XML supports domain names, not
network prefixes.

## Key paths

- `src-tauri/src/` — Rust lifecycle, settings, ACL, navigation, platform wiring
- `src-tauri/scripts/` — scripts injected into the remote console
- `app-ui/index.html` — bundled onboarding/retry/settings UI
- `android/` — Kotlin/XML/ProGuard Keystore, cookie, click, and update overlay plus deterministic patcher
- `macos/bundle_icons.py` — Xcode 26+ `actool` compiler and `assetutil` bundle verifier for `AppIcon.icon`
- [README](../README.md) — local build and signing commands
- [Future distribution work](../../../future/ui-app.md) — remaining external work
