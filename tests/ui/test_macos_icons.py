from __future__ import annotations

import json
import plistlib
import re
import struct
import subprocess
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from ui.app.macos import bundle_icons

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ICONS_DIR = _REPO_ROOT / "ui" / "app" / "src-tauri" / "icons"
_WEB_ICON_SVG = _REPO_ROOT / "ui" / "web" / "src" / "app" / "icon.svg"


def _paeth(left: int, up: int, up_left: int) -> int:
    pred = left + up - up_left
    pa, pb, pc = abs(pred - left), abs(pred - up), abs(pred - up_left)
    if pa <= pb and pa <= pc:
        return left
    return up if pb <= pc else up_left


def _unfilter_scanline(filter_type: int, scanline: bytearray, prev: bytearray) -> bytearray:
    stride = len(scanline)
    if filter_type == 0:
        return scanline
    if filter_type == 1:
        for i in range(4, stride):
            scanline[i] = (scanline[i] + scanline[i - 4]) & 0xFF
        return scanline
    if filter_type == 2:
        for i in range(stride):
            scanline[i] = (scanline[i] + prev[i]) & 0xFF
        return scanline
    if filter_type == 3:
        for i in range(stride):
            left = scanline[i - 4] if i >= 4 else 0
            scanline[i] = (scanline[i] + ((left + prev[i]) >> 1)) & 0xFF
        return scanline
    if filter_type == 4:
        for i in range(stride):
            left = scanline[i - 4] if i >= 4 else 0
            up_left = prev[i - 4] if i >= 4 else 0
            scanline[i] = (scanline[i] + _paeth(left, prev[i], up_left)) & 0xFF
        return scanline
    raise AssertionError(f"unsupported PNG filter type {filter_type}")


def _read_png_ihdr_and_idat(raw: bytes) -> tuple[int, int, bytes]:
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    width = height = 0
    idat = bytearray()
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        chunk_type = raw[pos + 4 : pos + 8]
        chunk_data = raw[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, compression, filter_method, interlace = (
                struct.unpack(">IIBBBBB", chunk_data)
            )
            assert (bit_depth, color_type, compression, filter_method, interlace) == (8, 6, 0, 0, 0)
        elif chunk_type == b"IDAT":
            idat.extend(chunk_data)
        elif chunk_type == b"IEND":
            break
    return width, height, bytes(idat)


def _decode_png_rgba(path: Path) -> tuple[int, int, list[tuple[int, int, int, int]]]:
    width, height, idat = _read_png_ihdr_and_idat(path.read_bytes())
    decompressed = zlib.decompress(idat)
    stride = width * 4
    rows: list[bytearray] = []
    offset = 0
    for _ in range(height):
        filter_type = decompressed[offset]
        scanline = bytearray(decompressed[offset + 1 : offset + 1 + stride])
        offset += 1 + stride
        prev = rows[-1] if rows else bytearray(stride)
        rows.append(_unfilter_scanline(filter_type, scanline, prev))

    pixels = [
        (row[i], row[i + 1], row[i + 2], row[i + 3]) for row in rows for i in range(0, stride, 4)
    ]
    return width, height, pixels


def test_icon_composer_manifest_defines_light_and_dark_plates() -> None:
    manifest = json.loads((_ICONS_DIR / "AppIcon.icon" / "icon.json").read_text(encoding="utf-8"))
    specializations = manifest["fill-specializations"]
    light = [s for s in specializations if "appearance" not in s]
    dark = [s for s in specializations if s.get("appearance") == "dark"]
    assert light == [{"value": {"solid": "srgb:1.00000,1.00000,1.00000,1.00000"}}]
    assert dark == [
        {"appearance": "dark", "value": {"solid": "srgb:0.16078,0.15686,0.14118,1.00000"}}
    ]
    assert "macOS" in manifest["supported-platforms"]["squares"]
    layer_names = [
        layer.get("image-name") for group in manifest["groups"] for layer in group["layers"]
    ]
    assert "M.svg" in layer_names


def test_icon_composer_svg_matches_web_brand_mark() -> None:
    web_d = re.search(r'd="([^"]+)"', _WEB_ICON_SVG.read_text(encoding="utf-8"))
    app_svg = (_ICONS_DIR / "AppIcon.icon" / "Assets" / "M.svg").read_text(encoding="utf-8")
    app_d = re.search(r'd="([^"]+)"', app_svg)
    assert web_d is not None
    assert app_d is not None
    assert app_d.group(1) == web_d.group(1)
    assert 'fill="#ED8755"' in app_svg
    scale_match = re.search(r"scale\(([0-9.]+)\)", app_svg)
    assert scale_match is not None
    scale = float(scale_match.group(1))
    assert 0.94 <= scale <= 1.00, f"expected ~78% macOS M scale (~0.968), got {scale}"


def test_tray_template_png_is_44x44_monochrome_on_transparent_and_desktop_pngs_stay_transparent() -> (
    None
):
    width, height, pixels = _decode_png_rgba(_ICONS_DIR / "tray-template.png")
    assert (width, height) == (44, 44)
    assert pixels[0][3] == 0
    assert pixels[width - 1][3] == 0
    assert pixels[-1][3] == 0
    opaque = [px for px in pixels if px[3] > 0]
    assert opaque
    assert all(px[:3] == (0, 0, 0) for px in opaque)

    for name in ("32x32.png", "128x128.png", "128x128@2x.png", "icon.png"):
        w, h, px = _decode_png_rgba(_ICONS_DIR / name)
        assert px[0][3] == 0, f"{name} ({w}x{h}) corner must stay transparent"


def test_fallback_icns_has_valid_header_and_nonzero_payload() -> None:
    icns = (_ICONS_DIR / "icon.icns").read_bytes()
    assert icns[:4] == b"icns"
    declared_len = struct.unpack(">I", icns[4:8])[0]
    assert declared_len == len(icns)
    assert len(icns) > 10_000


def test_parse_actool_major_version() -> None:
    sample = "/* com.apple.actool.version */\nbundle-version: 24411\nshort-bundle-version: 26.2\n"
    assert bundle_icons.parse_actool_major_version(sample) == 26
    assert bundle_icons.parse_actool_major_version("no version here") is None


def test_build_tauri_icon_overlay_preserves_existing_icons_and_appends_car(tmp_path: Path) -> None:
    assets_car = tmp_path / "Assets.car"
    assets_car.write_bytes(b"BOMStore")
    overlay = bundle_icons.build_tauri_icon_overlay(
        _REPO_ROOT / "ui" / "app" / "src-tauri" / "tauri.conf.json",
        assets_car,
    )
    icons = overlay["bundle"]["icon"]
    assert "icons/icon.icns" in icons
    assert "icons/32x32.png" in icons
    assert icons[-1] == str(assets_car.resolve())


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
    overlay = json.loads(overlay_path.read_text(encoding="utf-8"))
    assert overlay["bundle"]["icon"][-1] == str(assets_car.resolve())


def test_verify_macos_app_bundle_enforces_ats_car_plist_and_dark_entries(tmp_path: Path) -> None:
    app = tmp_path / "Meiva.app"
    resources = app / "Contents" / "Resources"
    resources.mkdir(parents=True)
    (resources / "icon.icns").write_bytes(b"icns\x00\x00\x00\x08")
    (resources / "Assets.car").write_bytes(b"compiled-car")
    plist_path = app / "Contents" / "Info.plist"
    base_plist: dict[str, Any] = {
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
