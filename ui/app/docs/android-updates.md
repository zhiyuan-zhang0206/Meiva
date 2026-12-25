# Android updates

The app never polls. One check runs per app session from the injected prompt
(`src-tauri/scripts/update-check.js`) through `app_check_update`: Rust reads
`/releases/latest/download/android-latest.json` on GitHub (`versionCode`,
`versionName`, `apkUrl`, `sha256`) and compares its build number with the installed one
(`BuildConfig.VERSION_CODE`). A strictly greater `versionCode` is the only
"newer" signal — `versionName` is a human milestone and may repeat across
builds. A newer build publishes `window.__MEIVA_APP__.update` (rendered in normal
layout flow by `AppUpdateBanner` in `ui/web`); every failure stays silent. Local
notifications are only the two host snapshot kinds (questions and unread output),
never an update prompt.

The manifest shape and rejection rules are pinned by the shared fixture
`scripts/codegen/tests/fixtures/android_update_manifest.json`, generated from
`build_android_release.py` and consumed by `src-tauri/src/update/mod.rs`. The IPC
command results and the published prompt payload are pinned by
`src-tauri/tests/fixtures/app_ipc_payloads.json`, shared by the Rust commands,
the `update-check.js` harness and the web bridge test; the same fixture also
pins the Kotlin update plugin's `info`/`install` command payloads against
`MeivaUpdatePlugin.kt`.

The banner's **Update** and the settings page's **Check for updates** share one
chain (`app_install_update`): re-read the manifest, download the APK over HTTPS
into the app cache, hash the stream, and refuse the file unless its SHA-256
matches the manifest. `MeivaUpdatePlugin` then requires the archive's package name
and signing-certificate set to equal the installed app's, opens the per-app
"install unknown apps" setting when that grant is missing, and otherwise hands a
`FileProvider` content URI to the system installer. The Tauri template already
declares that provider at `${applicationId}.fileprovider` with a cache path; the
overlay adds `REQUEST_INSTALL_PACKAGES`. The user still confirms the install: a
silent swap is not available to side-loaded apps. Every failure returns the
GitHub Latest download page, which both surfaces offer as the fallback.

The settings screen carries the About block: `app_update_info` supplies the
version name and build number without touching the network, and the manual
check renders its own status line. The remote console may run the same check and
install commands, but the manifest and download locations are fixed in Rust and
never come from the page.

Parent node: [Meiva App](app.md).
