#!/usr/bin/env python3
# meiva:link ui/app/docs/app.md

from __future__ import annotations

import argparse
import json
import plistlib
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypedDict, TypeGuard

MIN_ACTOOL_MAJOR = 26
DEFAULT_APP_ICON_NAME = "AppIcon"
_ICON_ASSET_TYPES = frozenset({"Icon Image", "IconImageStack", "IconGroup"})

CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class BundleVerificationSummary(TypedDict):
    app: str
    cf_bundle_icon_name: str
    cf_bundle_icon_file: str
    assets_car_bytes: int
    icon_types: list[str]
    appearances: list[str]


def _is_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def parse_actool_major_version(output: str) -> int | None:
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("short-bundle-version:"):
            version = line.removeprefix("short-bundle-version:").strip()
            major_part = version.split(".", 1)[0]
            if major_part.isdigit():
                return int(major_part)
    return None


def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        list(cmd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def ensure_actool_supported(*, runner: CommandRunner = _run) -> int:
    result = runner(["xcrun", "actool", "--version", "--output-format", "human-readable-text"])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"xcrun actool --version failed ({result.returncode}): {detail}")
    major = parse_actool_major_version(result.stdout)
    if major is None:
        raise RuntimeError(f"could not parse short-bundle-version from actool:\n{result.stdout}")
    if major < MIN_ACTOOL_MAJOR:
        raise RuntimeError(
            f"actool major version {major} < {MIN_ACTOOL_MAJOR}; "
            "Xcode 26+ is required to compile Icon Composer .icon bundles into Assets.car"
        )
    return major


def build_tauri_icon_overlay(
    tauri_config_path: Path, assets_car_path: Path
) -> dict[str, dict[str, list[str]]]:
    config: object = json.loads(tauri_config_path.read_text(encoding="utf-8"))
    if not _is_dict(config):
        raise TypeError(f"{tauri_config_path} root must be a JSON object")
    bundle: object = config.get("bundle")
    if not _is_dict(bundle):
        raise TypeError(f"{tauri_config_path} has no bundle object")
    raw_icons: object = bundle.get("icon")
    if not _is_list(raw_icons) or not all(isinstance(item, str) for item in raw_icons):
        raise TypeError(f"{tauri_config_path} has no bundle.icon string list")
    icons = [item for item in raw_icons if isinstance(item, str) and not item.endswith(".car")]
    icons.append(str(assets_car_path.resolve()))
    return {"bundle": {"icon": icons}}


def compile_icon_bundle(
    icon_bundle: Path,
    tauri_config: Path,
    out_dir: Path,
    *,
    app_icon: str = DEFAULT_APP_ICON_NAME,
    runner: CommandRunner = _run,
) -> tuple[Path, Path]:
    if not icon_bundle.is_dir():
        raise FileNotFoundError(f"icon bundle directory not found: {icon_bundle}")
    if not (icon_bundle / "icon.json").is_file():
        raise FileNotFoundError(f"icon bundle is missing icon.json: {icon_bundle}")

    major = ensure_actool_supported(runner=runner)
    out_dir.mkdir(parents=True, exist_ok=True)
    partial_plist = out_dir / "assetcatalog_generated_info.plist"

    cmd = [
        "xcrun",
        "actool",
        str(icon_bundle),
        "--compile",
        str(out_dir),
        "--output-format",
        "human-readable-text",
        "--notices",
        "--warnings",
        "--errors",
        "--output-partial-info-plist",
        str(partial_plist),
        "--app-icon",
        app_icon,
        "--include-all-app-icons",
        "--enable-on-demand-resources",
        "NO",
        "--development-region",
        "en",
        "--target-device",
        "mac",
        "--minimum-deployment-target",
        "26.0",
        "--platform",
        "macosx",
    ]
    result = runner(cmd)
    if result.returncode != 0:
        detail = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
        raise RuntimeError(f"xcrun actool failed ({result.returncode}):\n{detail}")

    assets_car = out_dir / "Assets.car"
    if not assets_car.is_file() or assets_car.stat().st_size == 0:
        raise RuntimeError(f"actool did not produce a non-empty Assets.car at {assets_car}")

    overlay = build_tauri_icon_overlay(tauri_config, assets_car)
    overlay_path = out_dir / "tauri.macos-icon.conf.json"
    overlay_path.write_text(json.dumps(overlay, indent=2) + "\n", encoding="utf-8")
    _ = sys.stdout.write(
        f"Compiled {icon_bundle} with actool {major}+ -> "
        f"{assets_car} ({assets_car.stat().st_size} bytes); overlay: {overlay_path}\n"
    )
    return assets_car, overlay_path


def validate_assetutil_entries(
    entries: Sequence[object],
    *,
    icon_name: str,
) -> tuple[list[str], list[str]]:
    icon_types_seen: set[str] = set()
    appearances_seen: set[str] = set()
    has_dark_appearance = False

    for entry in entries:
        if not _is_dict(entry):
            continue
        asset_type: object = entry.get("AssetType")
        name: object = entry.get("Name")
        if (
            isinstance(asset_type, str)
            and asset_type in _ICON_ASSET_TYPES
            and isinstance(name, str)
            and (name == icon_name or name.startswith(f"{icon_name}/"))
        ):
            icon_types_seen.add(asset_type)

        appearance: object = entry.get("Appearance")
        if isinstance(appearance, str) and appearance:
            appearances_seen.add(appearance)
            if "dark" in appearance.lower():
                has_dark_appearance = True

        layers: object = entry.get("Layers")
        if _is_list(layers):
            for layer in layers:
                if not _is_dict(layer):
                    continue
                layer_appearance: object = layer.get("Appearance")
                if isinstance(layer_appearance, str) and layer_appearance:
                    appearances_seen.add(layer_appearance)
                    if "dark" in layer_appearance.lower():
                        has_dark_appearance = True

    if not icon_types_seen:
        raise ValueError(
            f"Assets.car has no icon entries matching {icon_name!r} "
            f"(expected one of {sorted(_ICON_ASSET_TYPES)})"
        )
    if not has_dark_appearance:
        raise ValueError(
            f"Assets.car has no dark appearance entries (found appearances: "
            f"{sorted(appearances_seen)})"
        )
    return sorted(icon_types_seen), sorted(appearances_seen)


def verify_macos_app_bundle(
    app_bundle: Path,
    *,
    expected_icon_name: str = DEFAULT_APP_ICON_NAME,
    runner: CommandRunner = _run,
) -> BundleVerificationSummary:
    contents = app_bundle / "Contents"
    info_plist_path = contents / "Info.plist"
    if not info_plist_path.is_file():
        raise FileNotFoundError(f"Info.plist not found: {info_plist_path}")

    with info_plist_path.open("rb") as source:
        plist: object = plistlib.load(source)
    if not _is_dict(plist):
        raise TypeError(f"{info_plist_path} did not parse to a dictionary")

    ats: object = plist.get("NSAppTransportSecurity")
    if not _is_dict(ats) or ats.get("NSAllowsArbitraryLoadsInWebContent") is not True:
        raise ValueError("Info.plist is missing NSAllowsArbitraryLoadsInWebContent = true")
    if "NSAllowsArbitraryLoads" in ats:
        raise ValueError("Info.plist must not set blanket NSAllowsArbitraryLoads")

    icon_name: object = plist.get("CFBundleIconName")
    if not isinstance(icon_name, str) or not icon_name.strip():
        raise ValueError("Info.plist is missing a non-empty CFBundleIconName")
    if expected_icon_name and icon_name != expected_icon_name:
        raise ValueError(
            f"Info.plist CFBundleIconName={icon_name!r}, expected {expected_icon_name!r}"
        )

    icon_file: object = plist.get("CFBundleIconFile")
    if not isinstance(icon_file, str) or not icon_file.strip():
        raise ValueError("Info.plist is missing fallback CFBundleIconFile")
    icns_name = icon_file if icon_file.endswith(".icns") else f"{icon_file}.icns"
    icns_path = contents / "Resources" / icns_name
    if not icns_path.is_file() or icns_path.stat().st_size == 0:
        raise ValueError(f"fallback icns file missing or empty: {icns_path}")

    assets_car = contents / "Resources" / "Assets.car"
    if not assets_car.is_file() or assets_car.stat().st_size == 0:
        raise ValueError(f"Assets.car missing or empty: {assets_car}")

    result = runner(["xcrun", "--sdk", "macosx", "assetutil", "--info", str(assets_car)])
    if result.returncode != 0:
        result = runner(["assetutil", "--info", str(assets_car)])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"assetutil --info failed ({result.returncode}): {detail}")

    raw_entries: object = json.loads(result.stdout)
    if not _is_list(raw_entries):
        raise TypeError("assetutil --info did not return a JSON array")
    icon_types, appearances = validate_assetutil_entries(raw_entries, icon_name=icon_name)

    summary: BundleVerificationSummary = {
        "app": str(app_bundle),
        "cf_bundle_icon_name": icon_name,
        "cf_bundle_icon_file": icns_name,
        "assets_car_bytes": assets_car.stat().st_size,
        "icon_types": icon_types,
        "appearances": appearances,
    }
    _ = sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    return summary


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Compile and verify macOS Icon Composer Assets.car bundles for Meiva App."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    compile_cmd = sub.add_parser(
        "compile", help="Compile AppIcon.icon to Assets.car and Tauri overlay"
    )
    _ = compile_cmd.add_argument(
        "--icon",
        type=Path,
        default=Path("ui/app/src-tauri/icons/AppIcon.icon"),
        help="Path to the Icon Composer .icon bundle directory",
    )
    _ = compile_cmd.add_argument(
        "--tauri-config",
        type=Path,
        default=Path("ui/app/src-tauri/tauri.conf.json"),
        help="Path to the base tauri.conf.json",
    )
    _ = compile_cmd.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Output directory for Assets.car and tauri.macos-icon.conf.json",
    )
    _ = compile_cmd.add_argument(
        "--app-icon",
        default=DEFAULT_APP_ICON_NAME,
        help="App icon asset name passed to actool --app-icon",
    )

    verify_cmd = sub.add_parser("verify", help="Verify adaptive icon and ATS keys in a built .app")
    _ = verify_cmd.add_argument("--app", type=Path, required=True, help="Path to Meiva.app")
    _ = verify_cmd.add_argument(
        "--expected-icon-name",
        default=DEFAULT_APP_ICON_NAME,
        help="Expected CFBundleIconName (empty string skips exact name match)",
    )

    args = parser.parse_args(list(argv))
    command = str(args.command)
    if command == "compile":
        _ = compile_icon_bundle(
            Path(args.icon),
            Path(args.tauri_config),
            Path(args.out_dir),
            app_icon=str(args.app_icon),
        )
    elif command == "verify":
        _ = verify_macos_app_bundle(
            Path(args.app),
            expected_icon_name=str(args.expected_icon_name),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
