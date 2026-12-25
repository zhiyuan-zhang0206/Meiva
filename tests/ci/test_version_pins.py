# meiva:note
# Cargo and pnpm cannot read pyproject.toml, so the app crate and the frontend
# package carry pinned copies; those, the lockfiles and the generated OpenAPI
# document must stay equal to that one product version.
# meiva:link docs/conventions/engineering/host-versioning.md
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SEMVER = re.compile(r"\d+\.\d+\.\d+")


def _dict(value: object) -> dict[str, object]:
    assert is_object_dict(value)
    return value


def _str(value: object) -> str:
    assert isinstance(value, str)
    return value


def _toml(relative: str) -> dict[str, object]:
    return _dict(object_of(tomllib.loads, (_REPO_ROOT / relative).read_text(encoding="utf-8")))


def _json(relative: str) -> dict[str, object]:
    return _dict(object_of(json.loads, (_REPO_ROOT / relative).read_text(encoding="utf-8")))


def _locked_package(relative: str, name: str) -> str:
    packages = _toml(relative).get("package", [])
    assert is_object_list(packages)
    matches = [
        package
        for raw in packages
        if is_object_dict(package := raw) and package.get("name") == name
    ]
    assert len(matches) == 1, f"{relative} must list exactly one {name!r} package"
    return _str(matches[0]["version"])


def test_the_product_version_agrees_everywhere() -> None:
    version = _str(_dict(_toml("pyproject.toml")["project"])["version"])
    assert _SEMVER.fullmatch(version), f"version {version!r} is not X.Y.Z"
    copies = {
        "ui/app/src-tauri/Cargo.toml": _str(
            _dict(_toml("ui/app/src-tauri/Cargo.toml")["package"])["version"]
        ),
        "ui/app/src-tauri/Cargo.lock": _locked_package("ui/app/src-tauri/Cargo.lock", "meiva-app"),
        "ui/web/package.json": _str(_json("ui/web/package.json")["version"]),
        "ui/web/openapi.json": _str(_dict(_json("ui/web/openapi.json")["info"])["version"]),
        "uv.lock": _locked_package("uv.lock", "meiva"),
    }
    assert copies == dict.fromkeys(copies, version)
