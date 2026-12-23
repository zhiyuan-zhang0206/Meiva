# Meiva App

`ui/app` is the thin Tauri 2 app around Meiva's remotely served web console. It
does not bundle `ui/web`; the main webview loads the configured gate URL. One
Rust application targets macOS and Android.

## Local desktop development

Prerequisites are Rust stable plus the platform libraries required by Tauri 2.
The default desktop entry is the single origin `http://127.0.0.1:8280`. When the
configured entry stops answering, desktop tries that local origin and then the
`backupUrls` in order; the app has no built-in remote address. Both the native
window background and the bundled pre-auth screens (`#setup`, `#connecting`,
`#unreachable`) adapt to the OS light/dark theme (`#F0F2F4` Moonlight White in
light mode, `#292824` Coal Black in dark mode).

```bash
cd ui/app
cargo tauri dev
```

The persisted `settings.json` lives in Tauri's platform app-config directory.
It accepts `entryUrl`, `backupUrls`, and `autoLogin`. The console, native
login, and notifications all use the same browser origin.
Desktop auto-login reads the host's unified `<host_home>/meiva.token` (in
`MEIVA_NODE_HOME`, default `~/.meiva/host`, resolved by the canonical host-home
owner in `src-tauri/src/host_home.rs`, shared with the external-link
cluster-Chrome socket lookup) only when `autoLogin` is enabled. It requires an absolute regular
non-symlink file inside the host home, owned by the user with no group or other
permission bits, at most 1 KiB, holding a 32–256 character URL-safe token; it
refuses a missing or invalid file with an error log and never logs the value.
The native login posts the token only as a Bearer header to `POST
/api/auth/login` with the console origin in `X-Meiva-Browser-Origin` and
`Origin`.

For a production desktop bundle:

```bash
python3 ui/app/macos/bundle_icons.py compile \
  --icon ui/app/src-tauri/icons/AppIcon.icon \
  --tauri-config ui/app/src-tauri/tauri.conf.json \
  --out-dir /tmp/meiva-macos-icon
cd ui/app
cargo tauri build --config /tmp/meiva-macos-icon/tauri.macos-icon.conf.json
```

`bundle_icons.py compile` runs Xcode 26+ `xcrun actool` with stdin redirected
from `/dev/null` to compile `AppIcon.icon` into `Assets.car` and emits a Tauri
config overlay that hands the compiled catalog to `tauri-bundler` (which copies
`Assets.car` into `Contents/Resources/` and writes `CFBundleIconName`). On a
machine without Xcode 26+, `cargo tauri build` still bundles the legacy
`icon.icns` fallback.

The updater public key is checked into `tauri.conf.json`; its private key is
never stored in this repository. Use Tauri's `TAURI_SIGNING_PRIVATE_KEY` and
`TAURI_SIGNING_PRIVATE_KEY_PASSWORD` environment variables to produce updater
signatures. `cargo tauri build --no-sign` is the explicit unsigned validation
path.

## Icons

- **macOS 26+ adaptive app icon**: `src-tauri/icons/AppIcon.icon/` (Icon
  Composer `icon.json` + `Assets/M.svg`, matching `ui/web/src/app/icon.svg`):
  pure white `#FFFFFF` plate in Light appearance and Coal Black `#292824` plate
  in Dark appearance with the `#ED8755` brand `M`. Compiled to `Assets.car` at
  bundle time by `macos/bundle_icons.py` on `macos-26` (Xcode 26+) runners and
  verified by `macos/bundle_icons.py verify`.
- **Legacy macOS & DMG fallback**: `src-tauri/icons/icon.icns`, built from an
  Apple HIG `824×824` white superellipse plate on a `1024×1024` canvas with a
  subtle drop shadow and centered `#ED8755` `M`.
- **macOS menu bar tray icon**: `src-tauri/icons/tray-template.png` (`44×44` @2x
  monochrome black silhouette on transparent background), loaded explicitly in
  `src-tauri/src/desktop.rs` with `TrayIconBuilder::icon_as_template(true)` so
  macOS renders it white on dark menu bars and dark on light menu bars.
- **Cross-platform window/tray PNGs & Windows ICO**: `32x32.png`, `128x128.png`,
  `128x128@2x.png`, `icon.png`, and `icon.ico` keep the transparent `#ED8755`
  monogram.
- **Android launcher icons**: `mipmap-*` and the Coal Black `#292824`
  `ic_launcher_background.xml` live under `android/res/` and are copied into the
  generated Gradle project by `android/apply_overlay.py`.

## Android

The generated Gradle project is intentionally ignored. Generate it from the
installed Tauri version, then apply the checked-in overlay:

```bash
cd ui/app
cargo tauri android init --skip-targets-install
cd ../..
python3 ui/app/android/apply_overlay.py
cd ui/app
cargo tauri android build --apk
```

The overlay adds the Keystore, cookie, click, and update plugins,
notification/install permissions, network-security configuration,
JNI/reflection-safe ProGuard rules, system-bar inset handling, and optional
release signing. The click plugin persists each shown notification's id ->
`{tag, agent}` payload in app-private SharedPreferences so a tap resolves its
exact agent even after a cold launch. A CI keystore is enabled only when
`src-tauri/gen/android/keystore.properties` exists; see the release workflow
for the three Android signing secrets.

The shared onboarding page has one primary server field and an optional list of
backup addresses, one per line. A bare host means
`http://host:8280` (the single origin serving console and API); an `https`
URL keeps its default port and custom ports are kept as entered. Both bundled pre-auth screens (the onboarding page
and the gate's login page) render in English; the server/secret fields carry
`autocomplete="username"` / `"current-password"` so password managers offer to
fill an existing credential. The server field's placeholder is a neutral
`host or http://host:port` — the cluster address is never a bundled default. Both platforms normalize the address on save and resolve. A worktree cluster uses
its own `host:port` origin. Desktop uses the same page without a secret field.
The deploy default browser port and the normalization cases live in the shared
fixture `meiva_meta_harness/host_deploy/tests/fixtures/app_origins.json`.
Android's optional access token is logged in natively, saved to Android Keystore only after that login
succeeds, and exposed to the webview only as the resulting HTTP-only session
cookie. Android writes that cookie through a Kotlin `CookieManager` bridge,
because Wry cannot write Android WebView cookies.

Saving shows Connecting while Rust prepares the session and checks the entry
route. The native window opens the console once. Android reuses the existing
webview. The primary route uses one bounded HTTP probe, followed by the
configured fallback routes if it fails. The failure screen offers Retry.
Android allows plain HTTP only for private
targets (loopback, link-local, private LAN, or `100.64.0.0/10`). The macOS bundle
allows the webview to load HTTP on user-configured origins, including
Tailscale. Use HTTPS for public targets. See the
[app entry and trust boundary](docs/entry-and-trust.md).

## Disk hygiene on shared hosts

Compiling several architectures in one tree grows `src-tauri/target` to
many gigabytes and can fill a shared
host's disk. When building inside a shared-builder worktree,
either point `CARGO_TARGET_DIR` at a scratch path you delete afterwards,
or clean up when done:

```bash
cargo clean --manifest-path ui/app/src-tauri/Cargo.toml
```

## Verification

```bash
cd ui/app/src-tauri
cargo fmt --all --check
cargo clippy --all-targets -- -D warnings
cargo test
cargo check --target aarch64-linux-android
cd ../../..
.venv/bin/pytest tests/ui/test_android_overlay.py \
  tests/ui/test_app_ci.py \
  tests/ui/test_app_release_workflow.py \
  tests/ui/test_macos_icons.py \
  scripts/codegen/tests/test_build_app_update_manifest.py \
  scripts/codegen/tests/test_build_android_release.py -q
```

`release-client.yml` publishes macOS and Android together on GitHub Latest at
`client-v<version>`. It distributes the universal macOS DMG, Android APK, signed
macOS updater archive and signature, and one manifest per platform.

The standalone `app-v<version>` and `android-v<version>` tag workflows publish
platform milestones. Manual dispatches build artifacts for inspection.
`release-client.yml` requires the Tauri updater key for macOS and a signing keystore for
Android. Standalone macOS tag releases also require Apple Developer ID signing
and notarization.

See [the release flow](docs/app.md#build-and-release).
