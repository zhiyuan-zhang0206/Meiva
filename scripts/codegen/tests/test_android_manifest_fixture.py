# meiva:note
# The Rust Android updater consumes the same manifest cases; this owner test keeps the
# checked-in fixture derived from the manifest builder.
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.codegen import build_android_release as release

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "android_update_manifest.json"


def _producer_manifest() -> release.AndroidManifest:
    with TemporaryDirectory() as directory:
        apk = Path(directory) / "meiva-app-0.4.2.apk"
        _ = apk.write_bytes(b"release apk")
        return release.build_manifest(
            version_code=1_000_007,
            version_name="0.4.2",
            apk=apk,
            tag="client-v1.0.204",
            commit="a" * 40,
            repo="owner/Meiva",
            built_at="2026-10-17T03:04:05+00:00",
        )


def _expected(manifest: dict[str, object], *, sha256: str | None = None) -> dict[str, object]:
    return {
        "version_code": manifest["versionCode"],
        "version_name": manifest["versionName"],
        "apk_url": manifest["apkUrl"],
        "sha256": manifest["sha256"] if sha256 is None else sha256,
    }


def build_fixture() -> dict[str, object]:
    manifest = dict(_producer_manifest())
    digest = str(manifest["sha256"])
    valid_cases = [
        {
            "name": "producer_manifest",
            "manifest": manifest,
            "expected": _expected(manifest),
        },
        {
            "name": "uppercase_digest_is_normalized",
            "manifest": {**manifest, "sha256": digest.upper()},
            "expected": _expected(manifest, sha256=digest),
        },
        {
            "name": "unknown_extra_fields_are_ignored",
            "manifest": {**manifest, "futureField": {"note": "ignored"}},
            "expected": _expected(manifest),
        },
    ]
    invalid_cases: list[dict[str, object]] = [
        {"name": "empty_text", "text": "", "error": "json"},
        {"name": "malformed_json", "text": "{", "error": "json"},
        {
            "name": "missing_required_fields",
            "manifest": {"versionCode": 4003},
            "error": "json",
        },
        {
            "name": "zero_version_code",
            "manifest": {**manifest, "versionCode": 0},
            "error": "version_code",
        },
        {
            "name": "negative_version_code",
            "manifest": {**manifest, "versionCode": -1},
            "error": "json",
        },
        {
            "name": "blank_version_name",
            "manifest": {**manifest, "versionName": "  "},
            "error": "version_name",
        },
        {
            "name": "long_version_name",
            "manifest": {**manifest, "versionName": "9" * 65},
            "error": "version_name",
        },
        {
            "name": "http_apk_url",
            "manifest": {
                **manifest,
                "apkUrl": "http://github.com/owner/Meiva/releases/download/client-v1.0.204/a.apk",
            },
            "error": "apk_url",
        },
        {
            "name": "non_github_apk_url",
            "manifest": {**manifest, "apkUrl": "https://example.com/a.apk"},
            "error": "apk_url",
        },
        {
            "name": "credentialed_apk_url",
            "manifest": {**manifest, "apkUrl": "https://user:pass@github.com/x/y.apk"},
            "error": "apk_url",
        },
        {
            "name": "malformed_apk_url",
            "manifest": {**manifest, "apkUrl": "not a url"},
            "error": "apk_url",
        },
        {
            "name": "short_digest",
            "manifest": {**manifest, "sha256": "abc"},
            "error": "sha256",
        },
        {
            "name": "non_hex_digest",
            "manifest": {**manifest, "sha256": "z" * 64},
            "error": "sha256",
        },
    ]
    required = frozenset(release.AndroidManifest.__annotations__)
    assert frozenset(manifest) == required
    assert set(_expected(manifest)) == {"version_code", "version_name", "apk_url", "sha256"}
    return {"valid_cases": valid_cases, "invalid_cases": invalid_cases}


def render_fixture() -> str:
    return json.dumps(build_fixture(), indent=2) + "\n"


def test_the_shared_fixture_is_fresh_from_the_manifest_builder() -> None:
    assert _FIXTURE.read_text(encoding="utf-8") == render_fixture()
