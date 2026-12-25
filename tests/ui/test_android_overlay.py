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
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Protocol, TypedDict, cast

import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of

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


class _OverlayModule(Protocol):
    PACKAGE: str
    PERMISSIONS: tuple[str, ...]

    def patch_manifest(self, manifest_xml: str) -> str: ...
    def patch_gradle(self, build_gradle: str) -> str: ...
    def patch_main_activity(self, source: str) -> str: ...
    def apply(self, overlay_dir: Path, gen_dir: Path) -> None: ...


class _CommandSpec(TypedDict):
    command: str
    response: dict[str, object]


class _OutcomeSpec(TypedDict):
    response: dict[str, str]


class _InstallSpec(TypedDict):
    command: str
    args: dict[str, object]
    outcomes: list[_OutcomeSpec]


class _UpdatePluginFixture(TypedDict):
    info: _CommandSpec
    install: _InstallSpec


_FIXTURE_SCHEMA = TypeAdapter(dict[str, object])
_UPDATE_PLUGIN_SCHEMA = TypeAdapter(_UpdatePluginFixture)


def _load_overlay() -> _OverlayModule:
    """Import the patcher by path — `ui/app/android/` is not an import package."""
    spec = importlib.util.spec_from_file_location("apply_overlay", _OVERLAY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast("_OverlayModule", module)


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


def test_android_uses_tagged_notifications_and_distinct_tap_intents() -> None:
    plugin = (_OVERLAY.parent / "java" / "MeivaClickPlugin.kt").read_text()
    assert "manager.notify(args.tag, NOTIFICATION_ID, notification)" in plugin
    assert "manager.cancel(args.tag, NOTIFICATION_ID)" in plugin
    assert "it.tag == args.tag && it.id == NOTIFICATION_ID" in plugin
    assert ".appendPath(args.tag)" in plugin
    assert ".setContentIntent(tap(args))" in plugin
    assert "PendingIntent.FLAG_IMMUTABLE" in plugin
    assert "capture(activity.intent)" in plugin
    assert "capture(intent)" in plugin
    assert "MeivaNotificationContract.TAG_KEY" in plugin
    assert "MeivaNotificationContract.AGENT_KEY" in plugin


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


def test_android_update_plugin_source_matches_the_shared_ipc_fixture() -> None:
    fixture_path = (
        _REPO_ROOT / "ui" / "app" / "src-tauri" / "tests" / "fixtures" / "app_ipc_payloads.json"
    )
    fixture = _FIXTURE_SCHEMA.validate_python(
        object_of(json.loads, fixture_path.read_text(encoding="utf-8"))
    )
    plugin = _UPDATE_PLUGIN_SCHEMA.validate_python(fixture["android_update_plugin"])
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
