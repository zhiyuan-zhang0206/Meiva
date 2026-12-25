from __future__ import annotations

import json
import plistlib
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from ui.app.macos import bundle_icons

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ICONS_DIR = _REPO_ROOT / "ui" / "app" / "src-tauri" / "icons"
_WEB_ICON_SVG = _REPO_ROOT / "ui" / "web" / "src" / "app" / "icon.svg"


def test_validate_assetutil_entries_requires_icon_and_dark_appearance() -> None:
    valid: list[object] = [
        {"AssetType": "Icon Image", "Name": "AppIcon", "Scale": 2},
        {"AssetType": "IconGroup", "Name": "AppIcon/Group", "Appearance": "NSAppearanceNameAqua"},
        {
            "AssetType": "IconGroup",
            "Name": "AppIcon/Group",
            "Appearance": "NSAppearanceNameDarkAqua",
        },
    ]
    icon_types, appearances = bundle_icons.validate_assetutil_entries(valid, icon_name="AppIcon")
    assert "Icon Image" in icon_types
    assert "NSAppearanceNameDarkAqua" in appearances

    with pytest.raises(ValueError, match="no dark appearance entries"):
        bundle_icons.validate_assetutil_entries(valid[:2], icon_name="AppIcon")

    with pytest.raises(ValueError, match="no icon entries matching"):
        bundle_icons.validate_assetutil_entries(
            [
                {
                    "AssetType": "Color",
                    "Name": "AccentColor",
                    "Appearance": "NSAppearanceNameDarkAqua",
                }
            ],
            icon_name="AppIcon",
        )


def test_compile_icon_bundle_rejects_old_actool_and_emits_overlay(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run_old(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(
            list(cmd), 0, stdout="short-bundle-version: 16.4\n", stderr=""
        )

    with pytest.raises(RuntimeError, match=r"Xcode 26\+"):
        bundle_icons.compile_icon_bundle(
            _ICONS_DIR / "AppIcon.icon",
            _REPO_ROOT / "ui" / "app" / "src-tauri" / "tauri.conf.json",
            tmp_path / "out-old",
            runner=fake_run_old,
        )
    assert calls[0][:2] == ["xcrun", "actool"]

    calls.clear()

    def fake_run_26(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(cmd)
        calls.append(argv)
        if "--version" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout="short-bundle-version: 26.1\n", stderr=""
            )
        compile_dir = Path(argv[argv.index("--compile") + 1])
        (compile_dir / "Assets.car").write_bytes(b"fake-car-payload")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    assets_car, overlay_path = bundle_icons.compile_icon_bundle(
        _ICONS_DIR / "AppIcon.icon",
        _REPO_ROOT / "ui" / "app" / "src-tauri" / "tauri.conf.json",
        tmp_path / "out-26",
        runner=fake_run_26,
    )
    assert assets_car.is_file()
    assert overlay_path.is_file()
    assert "--app-icon" in calls[1]
    overlay = object_of(json.loads, overlay_path.read_text(encoding="utf-8"))
    assert is_object_dict(overlay)
    bundle = overlay["bundle"]
    assert is_object_dict(bundle)
    icons = bundle["icon"]
    assert is_object_list(icons)
    assert icons[-1] == str(assets_car.resolve())


def test_verify_macos_app_bundle_enforces_ats_car_plist_and_dark_entries(tmp_path: Path) -> None:
    app = tmp_path / "Meiva.app"
    resources = app / "Contents" / "Resources"
    resources.mkdir(parents=True)
    (resources / "icon.icns").write_bytes(b"icns\x00\x00\x00\x08")
    (resources / "Assets.car").write_bytes(b"compiled-car")
    plist_path = app / "Contents" / "Info.plist"
    base_plist: dict[str, object] = {
        "NSAppTransportSecurity": {"NSAllowsArbitraryLoadsInWebContent": True},
        "CFBundleIconName": "AppIcon",
        "CFBundleIconFile": "icon.icns",
    }
    plist_path.write_bytes(plistlib.dumps(base_plist))

    assetutil_payload = json.dumps(
        [
            {"AssetType": "Icon Image", "Name": "AppIcon", "Scale": 2},
            {
                "AssetType": "IconImageStack",
                "Name": "AppIcon",
                "Layers": [
                    {"Appearance": "NSAppearanceNameAqua"},
                    {"Appearance": "NSAppearanceNameDarkAqua"},
                ],
            },
        ]
    )

    def fake_assetutil(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(cmd), 0, stdout=assetutil_payload, stderr="")

    summary = bundle_icons.verify_macos_app_bundle(app, runner=fake_assetutil)
    assert summary["cf_bundle_icon_name"] == "AppIcon"
    assert "NSAppearanceNameDarkAqua" in summary["appearances"]

    broken = dict(base_plist)
    broken.pop("CFBundleIconName")
    plist_path.write_bytes(plistlib.dumps(broken))
    with pytest.raises(ValueError, match="CFBundleIconName"):
        bundle_icons.verify_macos_app_bundle(app, runner=fake_assetutil)
