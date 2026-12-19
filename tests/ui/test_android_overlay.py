"""The Android overlay patcher (`ui/app/android/apply_overlay.py`).

The overlay edits a file this repo does not own — the AndroidManifest.xml that
`cargo tauri android init` generates — and only the release workflow ever runs
it, on a machine with an Android SDK. Nothing else would catch a patcher that
silently stopped applying, so the manifest transform is tested here against the
real Tauri 2 template shape.

The fixture below is the template verbatim (tauri-cli 2.11
`templates/mobile/android/app/src/main/AndroidManifest.xml`) with its handlebars
placeholders filled in the way the generator fills them.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OVERLAY = _REPO_ROOT / "ui" / "app" / "android" / "apply_overlay.py"
_ANDROID_NS = "http://schemas.android.com/apk/res/android"

GENERATED_MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <uses-permission android:name="android.permission.INTERNET" />

    <!-- AndroidTV support -->
    <uses-feature android:name="android.software.leanback" android:required="false" />

    <application
        android:icon="@mipmap/ic_launcher"
        android:label="@string/app_name"
        android:theme="@style/Theme.meiva"
        android:usesCleartextTraffic="true">
        <activity
            android:configChanges="orientation|keyboardHidden|keyboard|screenSize|locale|smallestScreenSize|screenLayout|uiMode"
            android:launchMode="singleTask"
            android:label="@string/main_activity_title"
            android:name=".MainActivity"
            android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
                <category android:name="android.intent.category.LEANBACK_LAUNCHER" />
            </intent-filter>
        </activity>

        <provider
          android:name="androidx.core.content.FileProvider"
          android:authorities="com.meiva.app.fileprovider"
          android:exported="false"
          android:grantUriPermissions="true">
          <meta-data
            android:name="android.support.FILE_PROVIDER_PATHS"
            android:resource="@xml/file_paths" />
        </provider>
    </application>
</manifest>
"""

GENERATED_GRADLE = """import java.util.Properties

plugins {
    id("com.android.application")
}

android {
    compileSdk = 36
    buildTypes {
        getByName("debug") {
            isDebuggable = true
        }
        getByName("release") {
            isMinifyEnabled = true
        }
    }
}
"""

GENERATED_MAIN_ACTIVITY = """package com.meiva.app

import android.os.Bundle
import androidx.activity.enableEdgeToEdge
import app.tauri.plugin.TauriActivity

class MainActivity : TauriActivity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    enableEdgeToEdge()
    super.onCreate(savedInstanceState)
  }
}
"""


def _write_generated(tmp_path: Path) -> Path:
    main = tmp_path / "app" / "src" / "main"
    main.mkdir(parents=True)
    (main / "AndroidManifest.xml").write_text(GENERATED_MANIFEST)
    (tmp_path / "app" / "build.gradle.kts").write_text(GENERATED_GRADLE)
    package = main / "java" / Path(*overlay.PACKAGE.split("."))
    package.mkdir(parents=True)
    (package / "MainActivity.kt").write_text(GENERATED_MAIN_ACTIVITY)
    return main


def _load_overlay():
    """Import the patcher by path — `ui/app/android/` is not an import package."""
    spec = importlib.util.spec_from_file_location("apply_overlay", _OVERLAY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


overlay = _load_overlay()


def _attr(element: ET.Element, name: str) -> str | None:
    return element.get(f"{{{_ANDROID_NS}}}{name}")


@pytest.fixture
def patched() -> ET.Element:
    # The source is the fixed generated-manifest fixture above, not untrusted XML.
    return ET.fromstring(overlay.patch_manifest(GENERATED_MANIFEST))  # noqa: S314


def test_adds_the_permissions_the_app_needs(patched: ET.Element) -> None:
    names = {_attr(e, "name") for e in patched.findall("uses-permission")}
    assert set(overlay.PERMISSIONS) <= names
    # The template's own permission must survive the patch.
    assert "android.permission.INTERNET" in names


def test_requests_the_package_install_permission(patched: ET.Element) -> None:
    names = {_attr(e, "name") for e in patched.findall("uses-permission")}
    assert "android.permission.REQUEST_INSTALL_PACKAGES" in names


def test_does_not_declare_a_foreground_service(patched: ET.Element) -> None:
    application = patched.find("application")
    assert application is not None
    assert application.findall("service") == []
    names = {_attr(e, "name") for e in patched.findall("uses-permission")}
    assert "android.permission.FOREGROUND_SERVICE" not in names
    assert "android.permission.FOREGROUND_SERVICE_SPECIAL_USE" not in names


def test_points_the_application_at_the_network_security_config(patched: ET.Element) -> None:
    application = patched.find("application")
    assert application is not None
    assert _attr(application, "networkSecurityConfig") == "@xml/network_security_config"
    # The blanket flag and the config would be two answers to one question.
    assert _attr(application, "usesCleartextTraffic") is None


def test_keeps_the_template_activity_and_provider(patched: ET.Element) -> None:
    application = patched.find("application")
    assert application is not None
    assert [_attr(e, "name") for e in application.findall("activity")] == [".MainActivity"]
    assert len(application.findall("provider")) == 1


def test_is_idempotent() -> None:
    """The workflow may re-run the overlay on an already-patched tree; a second
    pass must not stack duplicate permissions or a second <service>."""
    once = overlay.patch_manifest(GENERATED_MANIFEST)
    twice = overlay.patch_manifest(once)
    assert once == twice


def test_gradle_overlay_reads_ci_signing_properties_only_when_present() -> None:
    patched = overlay.patch_gradle(GENERATED_GRADLE)
    assert "import java.io.FileInputStream" in patched
    assert 'rootProject.file("keystore.properties")' in patched
    assert 'create("release")' in patched
    assert 'signingConfig = signingConfigs.getByName("release")' in patched
    assert "if (keystorePropertiesFile.exists())" in patched


def test_gradle_overlay_is_idempotent() -> None:
    once = overlay.patch_gradle(GENERATED_GRADLE)
    assert overlay.patch_gradle(once) == once


def test_gradle_overlay_rejects_an_unknown_template() -> None:
    with pytest.raises(ValueError):
        overlay.patch_gradle("plugins {}\n")


def test_rejects_a_manifest_it_does_not_recognise() -> None:
    """Failing loudly beats shipping an APK whose background residency was
    silently never wired up."""
    with pytest.raises(ValueError):
        overlay.patch_manifest("<manifest/>")
    with pytest.raises(ValueError):
        overlay.patch_manifest("<something-else/>")


def test_the_kotlin_sources_match_the_package_the_patcher_installs_into() -> None:
    """`register_android_plugin` looks the class up by fully qualified name, so
    the Kotlin `package` line, the patcher's install path and the Rust constant
    have to agree; a mismatch only shows up as a runtime failure on a device."""
    java_dir = _OVERLAY.parent / "java"
    sources = sorted(java_dir.glob("*.kt"))
    assert sources, "the overlay must carry the Kotlin sources"
    for source in sources:
        assert f"package {overlay.PACKAGE}" in source.read_text()

    rust = (_REPO_ROOT / "ui" / "app" / "src-tauri" / "src" / "android.rs").read_text()
    assert f'PLUGIN_PACKAGE: &str = "{overlay.PACKAGE}"' in rust


def test_overlay_carries_the_keystore_secret_plugin() -> None:
    """The generated Android tree is ignored, so the source overlay is the
    only durable home for the Keystore implementation and its plugin bridge."""
    java_dir = _OVERLAY.parent / "java"
    store = (java_dir / "MeivaSecretStore.kt").read_text()
    plugin = (java_dir / "MeivaSecretPlugin.kt").read_text()
    assert "AndroidKeyStore" in store
    assert "AES/GCM/NoPadding" in store
    assert "class MeivaSecretPlugin" in plugin
    assert all(command in plugin for command in ("fun save", "fun get", "fun clear"))


def test_click_plugin_persists_and_returns_the_notification_tap_payload() -> None:
    """The tap intent carries only the numeric id, so the plugin must remember the tag and
    agent by id in durable storage and return that exact payload."""
    plugin = (_OVERLAY.parent / "java" / "MeivaClickPlugin.kt").read_text()
    assert "getSharedPreferences" in plugin
    assert "commit()" in plugin
    assert "fun remember" in plugin
    assert "pendingClick: Boolean" not in plugin
    assert 'result.put("pending"' not in plugin


def test_click_plugin_uses_the_generated_contract_and_bounds_the_map() -> None:
    plugin = (_OVERLAY.parent / "java" / "MeivaClickPlugin.kt").read_text()
    contract = (_OVERLAY.parent / "java" / "MeivaNotificationContract.kt").read_text()
    for constant in (
        "TAG_KEY",
        "AGENT_KEY",
        "encodePayload",
        "decodePayload",
        "MAX_STORED_PAYLOADS",
    ):
        assert f"MeivaNotificationContract.{constant}" in plugin
    assert "fun resolve" in plugin
    assert "fun forget" in plugin
    assert "activeNotifications" in plugin
    assert "allocateId" in plugin
    assert "NotificationId" in contract


def test_the_android_click_contract_is_generated_from_the_shared_fixture() -> None:
    """The Kotlin payload keys, storage encoding and map bound come from the shared
    notifications fixture, so renaming one side fails the freshness check instead of a device."""
    import importlib.util

    generator_path = _REPO_ROOT / "scripts" / "codegen" / "android_notification_contract.py"
    spec = importlib.util.spec_from_file_location("android_notification_contract", generator_path)
    assert spec and spec.loader
    generator = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = generator
    spec.loader.exec_module(generator)
    fixture = generator.NotificationFixture.model_validate_json(
        generator.FIXTURE_PATH.read_text(encoding="utf-8")
    )
    rendered = generator.render_contract(fixture)
    checked_in = (_OVERLAY.parent / "java" / "MeivaNotificationContract.kt").read_text(
        encoding="utf-8"
    )
    assert checked_in == rendered
    click = fixture.android_click
    assert f'const val TAG_KEY = "{click.pending_keys[0]}"' in rendered
    assert f'const val AGENT_KEY = "{click.pending_keys[1]}"' in rendered
    assert f"const val MAX_STORED_PAYLOADS = {click.max_stored_payloads}" in rendered
    rust = (_REPO_ROOT / "ui" / "app" / "src-tauri" / "src" / "android.rs").read_text(
        encoding="utf-8"
    )
    plugin = (_OVERLAY.parent / "java" / "MeivaClickPlugin.kt").read_text(encoding="utf-8")
    for command in ("remember", "resolve", "forget"):
        assert (
            f'_{command.upper()}_COMMAND: &str = "{getattr(click, command + "_command")}"' in rust
        )
        assert f"fun {getattr(click, command + '_command')}(invoke: Invoke)" in plugin
    assert f"fun {click.take_pending_command}(invoke: Invoke)" in plugin


def test_apply_copies_the_keystore_sources_into_the_generated_package(tmp_path: Path) -> None:
    main = _write_generated(tmp_path)

    overlay.apply(_OVERLAY.parent, tmp_path)

    package = main / "java" / Path(*overlay.PACKAGE.split("."))
    assert (package / "MeivaSecretStore.kt").is_file()
    assert (package / "MeivaSecretPlugin.kt").is_file()


def test_apply_copies_the_update_installer_plugin_into_the_generated_package(
    tmp_path: Path,
) -> None:
    main = _write_generated(tmp_path)

    overlay.apply(_OVERLAY.parent, tmp_path)

    package = main / "java" / Path(*overlay.PACKAGE.split("."))
    plugin = (package / "MeivaUpdatePlugin.kt").read_text()
    assert "class MeivaUpdatePlugin" in plugin
    assert "getPackageArchiveInfo" in plugin
    assert "FileProvider.getUriForFile" in plugin


def test_apply_copies_the_cookie_injection_plugin_into_the_generated_package(
    tmp_path: Path,
) -> None:
    main = _write_generated(tmp_path)

    overlay.apply(_OVERLAY.parent, tmp_path)

    package = main / "java" / Path(*overlay.PACKAGE.split("."))
    assert (package / "MeivaCookiePlugin.kt").is_file()
    assert (package / "MeivaClickPlugin.kt").is_file()
    assert (package / "MeivaNotificationContract.kt").is_file()


def test_apply_copies_the_proguard_rules_that_preserve_plugin_reflection(
    tmp_path: Path,
) -> None:
    _write_generated(tmp_path)

    overlay.apply(_OVERLAY.parent, tmp_path)
    overlay.apply(_OVERLAY.parent, tmp_path)

    rules = (tmp_path / "app" / "proguard-meiva.pro").read_text()
    assert "-keep class com.meiva.app.** { *; }" in rules


def test_activity_pads_the_content_root_by_the_system_bar_insets() -> None:
    patched = overlay.patch_main_activity(GENERATED_MAIN_ACTIVITY)
    assert overlay._MAIN_ACTIVITY_MARKER in patched
    assert "WindowInsetsCompat.Type.systemBars()" in patched
    assert "WindowInsetsCompat.Type.displayCutout()" in patched
    assert "setPadding(bars.left, bars.top, bars.right, bars.bottom)" in patched
    assert "      insets.inset(bars.left, bars.top, bars.right, bars.bottom)\n    }" in patched
    assert "insets" not in {line.strip() for line in patched.splitlines()}
    assert "ViewCompat.requestApplyInsets(meivaContent)" in patched
    assert "enableEdgeToEdge()" in patched
    assert patched.count("import android.os.Bundle") == 1
    assert "import androidx.core.view.WindowInsetsCompat" in patched


def test_activity_patch_is_idempotent() -> None:
    once = overlay.patch_main_activity(GENERATED_MAIN_ACTIVITY)
    assert overlay.patch_main_activity(once) == once


def test_activity_patch_rejects_an_unknown_template() -> None:
    with pytest.raises(ValueError):
        overlay.patch_main_activity("class MainActivity : TauriActivity()\n")


def test_apply_patches_the_generated_activity(tmp_path: Path) -> None:
    main = _write_generated(tmp_path)
    overlay.apply(_OVERLAY.parent, tmp_path)
    source = (main / "java" / Path(*overlay.PACKAGE.split(".")) / "MainActivity.kt").read_text()
    assert "WindowInsetsCompat.Type.systemBars()" in source


def test_apply_copies_the_brand_launcher_icons_into_generated_resources(
    tmp_path: Path,
) -> None:
    main = _write_generated(tmp_path)
    overlay.apply(_OVERLAY.parent, tmp_path)
    bg_xml = (main / "res" / "values" / "ic_launcher_background.xml").read_text()
    assert "#292824" in bg_xml
    for density in ("mdpi", "hdpi", "xhdpi", "xxhdpi", "xxxhdpi"):
        mip = main / "res" / f"mipmap-{density}"
        assert (mip / "ic_launcher.png").is_file()
        assert (mip / "ic_launcher_round.png").is_file()
        assert (mip / "ic_launcher_foreground.png").is_file()


def test_android_launcher_icons_keep_enlarged_brand_mark_proportions() -> None:
    from PIL import Image

    mip = _OVERLAY.parent / "res" / "mipmap-xxxhdpi"

    def orange_width_ratio(path: Path) -> float:
        im = Image.open(path).convert("RGBA")
        width = im.size[0]
        raw = im.tobytes()
        xs: list[int] = []
        for idx in range(0, len(raw), 4):
            r, g, b, a = raw[idx], raw[idx + 1], raw[idx + 2], raw[idx + 3]
            if a > 30 and r > 180 and g < 180 and b < 140:
                xs.append((idx // 4) % width)
        assert xs, f"no brand orange pixels found in {path.name}"
        return (max(xs) - min(xs) + 1) / width

    assert 0.53 <= orange_width_ratio(mip / "ic_launcher_foreground.png") <= 0.57
    assert 0.74 <= orange_width_ratio(mip / "ic_launcher.png") <= 0.79
    assert 0.78 <= orange_width_ratio(mip / "ic_launcher_round.png") <= 0.83


def test_android_update_plugin_source_matches_the_shared_ipc_fixture() -> None:
    fixture_path = (
        _REPO_ROOT / "ui" / "app" / "src-tauri" / "tests" / "fixtures" / "app_ipc_payloads.json"
    )
    plugin = json.loads(fixture_path.read_text(encoding="utf-8"))["android_update_plugin"]
    source = (_OVERLAY.parent / "java" / "MeivaUpdatePlugin.kt").read_text(encoding="utf-8")
    assert f"fun {plugin['info']['command']}(invoke: Invoke)" in source
    assert f"fun {plugin['install']['command']}(invoke: Invoke)" in source
    for field in plugin["info"]["response"]:
        assert f'result.put("{field}"' in source
    for field in plugin["install"]["args"]:
        assert f"var {field}: String" in source
    for outcome in plugin["install"]["outcomes"]:
        assert outcome["response"]["status"] in source
        if "reason" in outcome["response"]:
            assert 'result.put("reason"' in source
