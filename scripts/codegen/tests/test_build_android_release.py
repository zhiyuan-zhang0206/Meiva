from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from scripts.codegen import build_android_release as release


def _object(text: str) -> dict[str, object]:
    decoded = object_of(json.loads, text)
    if not is_object_dict(decoded):
        raise AssertionError(f"expected a JSON object, got {type(decoded).__name__}")
    return decoded


def _apk(directory: Path) -> Path:
    apk = directory / "meiva-app-0.4.2.apk"
    apk.write_bytes(b"release apk")
    return apk


def test_version_code_stays_above_the_semver_derived_codes() -> None:
    assert release.build_version_code(1) > release.LEGACY_VERSION_CODE


@pytest.mark.parametrize("build_number", [0])
def test_version_code_rejects_a_missing_build_number(build_number: int) -> None:
    with pytest.raises(ValueError, match="build number must be positive"):
        release.build_version_code(build_number)


def test_manifest_describes_the_staged_apk(tmp_path: Path) -> None:
    apk = _apk(tmp_path)

    manifest = release.build_manifest(
        version_code=1_000_007,
        version_name="0.4.2",
        apk=apk,
        tag="client-v1.0.204",
        commit="a" * 40,
        repo="owner/Meiva",
        built_at="2026-10-17T03:04:05+00:00",
    )

    assert manifest == {
        "versionCode": 1_000_007,
        "versionName": "0.4.2",
        "apkUrl": "https://github.com/owner/Meiva/releases/download/client-v1.0.204/meiva-app-0.4.2.apk",
        "sha256": hashlib.sha256(b"release apk").hexdigest(),
        "commit": "a" * 40,
        "builtAt": "2026-10-17T03:04:05Z",
    }


def test_manifest_defaults_built_at_to_utc_now(tmp_path: Path) -> None:
    apk = _apk(tmp_path)
    out = tmp_path / "android-latest.json"

    exit_code = release.main(
        [
            "manifest",
            "--version-code",
            "1000009",
            "--version-name",
            "0.4.2",
            "--tag",
            "client-v1.0.204",
            "--apk",
            str(apk),
            "--commit",
            "c" * 40,
            "--repo",
            "owner/Meiva",
            "--out",
            str(out),
        ]
    )

    assert exit_code == 0
    manifest = _object(out.read_text(encoding="utf-8"))
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(manifest["builtAt"]))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tag", "android-latest"),
        ("commit", "A" * 40),
    ],
)
def test_manifest_rejects_identity_values_it_cannot_publish(
    tmp_path: Path, field: str, value: str
) -> None:
    overrides = {field: value}

    with pytest.raises(ValueError):
        _build(tmp_path, **overrides)


def _build(
    directory: Path,
    *,
    tag: str = "client-v1.0.204",
    commit: str = "d" * 40,
    repo: str = "owner/Meiva",
    version_name: str = "0.4.2",
) -> release.AndroidManifest:
    return release.build_manifest(
        version_code=1_000_010,
        version_name=version_name,
        apk=_apk(directory),
        tag=tag,
        commit=commit,
        repo=repo,
        built_at="2026-10-17T03:04:05Z",
    )


def _previous_manifest(directory: Path, version_code: int) -> Path:
    path = directory / "android-latest.json"
    path.write_text(json.dumps({"versionCode": version_code}), encoding="utf-8")
    return path


def test_guard_accepts_a_newer_code(tmp_path: Path) -> None:
    release.assert_version_code_advances(
        current=_previous_manifest(tmp_path, 1_000_016), version_code=1_000_017
    )


@pytest.mark.parametrize("previous", [1_000_017])
def test_guard_refuses_a_code_that_does_not_advance(tmp_path: Path, previous: int) -> None:
    with pytest.raises(ValueError, match="already advertises"):
        release.assert_version_code_advances(
            current=_previous_manifest(tmp_path, previous), version_code=1_000_017
        )


@pytest.mark.parametrize("body", [{}])
def test_guard_rejects_a_manifest_without_an_integer_code(
    tmp_path: Path, body: dict[str, object]
) -> None:
    current = tmp_path / "android-latest.json"
    current.write_text(json.dumps(body), encoding="utf-8")

    with pytest.raises(TypeError, match="no integer versionCode"):
        release.assert_version_code_advances(current=current, version_code=1_000_017)
