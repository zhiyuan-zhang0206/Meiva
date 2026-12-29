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


def _toml(text: str) -> dict[str, object]:
    return _dict(object_of(tomllib.loads, text))


def _json(text: str) -> dict[str, object]:
    return _dict(object_of(json.loads, text))


def _locked_package(text: str, name: str) -> str:
    packages = _toml(text).get("package", [])
    assert is_object_list(packages)
    matches = [
        package
        for raw in packages
        if is_object_dict(package := raw) and package.get("name") == name
    ]
    assert len(matches) == 1, f"lockfile must list exactly one {name!r} package"
    return _str(matches[0]["version"])


def test_the_product_version_agrees_everywhere() -> None:
    project = _toml((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = _str(_dict(project["project"])["version"])
    assert _SEMVER.fullmatch(version), f"version {version!r} is not X.Y.Z"

    cargo = _toml((_REPO_ROOT / "ui/app/src-tauri/Cargo.toml").read_text(encoding="utf-8"))
    cargo_lock = (_REPO_ROOT / "ui/app/src-tauri/Cargo.lock").read_text(encoding="utf-8")
    web = _json((_REPO_ROOT / "ui/web/package.json").read_text(encoding="utf-8"))
    openapi = _json((_REPO_ROOT / "ui/web/openapi.json").read_text(encoding="utf-8"))
    python_lock = (_REPO_ROOT / "uv.lock").read_text(encoding="utf-8")
    copies = {
        "ui/app/src-tauri/Cargo.toml": _str(_dict(cargo["package"])["version"]),
        "ui/app/src-tauri/Cargo.lock": _locked_package(cargo_lock, "meiva-app"),
        "ui/web/package.json": _str(web["version"]),
        "ui/web/openapi.json": _str(_dict(openapi["info"])["version"]),
        "uv.lock": _locked_package(python_lock, "meiva"),
    }
    assert copies == dict.fromkeys(copies, version)
