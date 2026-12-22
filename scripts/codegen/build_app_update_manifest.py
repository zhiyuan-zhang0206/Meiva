#!/usr/bin/env python3
"""Build Tauri's static ``latest.json`` from app release artifacts.

The desktop updater consumes signed ``.app.tar.gz`` archives, not the
user-facing DMG installer. A release built without the optional updater key
still gets a valid manifest with no platform entries: the release pipeline
remains testable, while clients correctly find no installable update rather
than being handed an unverifiable archive.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NotRequired, TypedDict, TypeGuard
from urllib.parse import quote

DEFAULT_TAURI_CONFIG = Path(__file__).resolve().parents[2] / "ui/app/src-tauri/tauri.conf.json"

_TAG = re.compile(r"(?P<kind>app|client)-v(?P<version>\d+\.\d+\.\d+)\Z")
_SEMVER = re.compile(r"(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")


def semver_tuple(version: str) -> tuple[int, int, int]:
    match = _SEMVER.fullmatch(version)
    if match is None:
        raise ValueError(f"'{version}' is not a <major>.<minor>.<patch> version")
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
    )


def build_version_name(cargo_version: str, build_number: int) -> str:
    if build_number < 1:
        raise ValueError(f"build number must be positive, got {build_number}")
    major, minor, patch = semver_tuple(cargo_version)
    return f"{major}.{minor}.{patch + build_number}"


def _decoded(decode: Callable[[str], object], text: str) -> object:
    return decode(text)


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_str_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return _is_raw_dict(value) and all(isinstance(key, str) for key in value)


def assert_version_advances(*, current: Path, version: str) -> None:
    candidate = semver_tuple(version)
    body = _decoded(json.loads, current.read_text(encoding="utf-8"))
    if not _is_str_object_dict(body):
        raise TypeError(f"{current} is not a manifest object")
    previous_raw = body.get("version")
    if not isinstance(previous_raw, str):
        raise TypeError(f"{current} has no string version")
    previous = semver_tuple(previous_raw)
    if candidate <= previous:
        raise ValueError(f"refusing version {version}: Latest already advertises {previous_raw}")


def _signed_archive(artifacts: Path, pattern: str, label: str) -> tuple[Path, str] | None:
    signed: list[tuple[Path, str]] = []
    for archive in sorted(artifacts.glob(pattern)):
        signature_path = archive.with_name(f"{archive.name}.sig")
        if not signature_path.is_file():
            continue
        signature = signature_path.read_text(encoding="utf-8").strip()
        if signature:
            signed.append((archive, signature))
    if len(signed) > 1:
        names = ", ".join(archive.name for archive, _ in signed)
        raise ValueError(f"multiple {label} updater archives: {names}")
    return signed[0] if signed else None


def _canonical_base64(encoded: bytes) -> bytes:
    decoded = base64.b64decode(encoded, validate=True)
    if base64.b64encode(decoded) != encoded:
        raise ValueError("non-canonical base64")
    return decoded


def _minisign_lines(encoded: str) -> list[bytes]:
    text = _canonical_base64(encoded.encode("ascii"))
    _ = text.decode("utf-8")
    return text.replace(b"\r\n", b"\n").removesuffix(b"\n").split(b"\n")


def _minisign_pubkey(config: Path) -> bytes:
    entry = _decoded(json.loads, config.read_text(encoding="utf-8"))
    for field in ("plugins", "updater", "pubkey"):
        entry = entry.get(field) if _is_str_object_dict(entry) else None
    if not isinstance(entry, str):
        raise TypeError(f"{config} requires an updater public key")
    lines = _minisign_lines(entry)
    if len(lines) != 2 or not lines[0].startswith(b"untrusted comment: "):
        raise ValueError(f"{config} contains an invalid minisign public key")
    packet = _canonical_base64(lines[1])
    if len(packet) != 42 or packet[:2] != b"Ed":
        raise ValueError(f"{config} contains an invalid minisign public key")
    return packet


def _verify_signature(archive: Path, signature: str, config: Path) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    trusted_prefix = b"trusted comment: "
    try:
        untrusted, encoded, trusted, encoded_global = _minisign_lines(signature)
        packet = _canonical_base64(encoded)
        global_signature = _canonical_base64(encoded_global)
    except ValueError as error:
        raise ValueError(f"{archive.name} has an invalid minisign signature") from error

    algorithm = packet[:2]
    if (
        not untrusted.startswith(b"untrusted comment: ")
        or not trusted.startswith(trusted_prefix)
        or len(packet) != 74
        or algorithm not in {b"ED", b"Ed"}
        or len(global_signature) != 64
    ):
        raise ValueError(f"{archive.name} has an invalid minisign signature")

    public_key = _minisign_pubkey(config)
    if packet[2:10] != public_key[2:10]:
        raise ValueError(f"{archive.name} signature key ID does not match the updater public key")

    key = Ed25519PublicKey.from_public_bytes(public_key[10:])
    if algorithm == b"ED":
        with archive.open("rb") as stream:
            message = hashlib.file_digest(stream, hashlib.blake2b).digest()
    else:
        message = archive.read_bytes()
    file_signature = packet[10:]
    try:
        key.verify(file_signature, message)
        key.verify(global_signature, file_signature + trusted.removeprefix(trusted_prefix))
    except InvalidSignature as error:
        raise ValueError(f"{archive.name} minisign signature verification failed") from error


def _platform_entry(repo: str, tag: str, archive: Path, signature: str) -> dict[str, str]:
    asset = quote(archive.name, safe="")
    return {
        "url": f"https://github.com/{repo}/releases/download/{tag}/{asset}",
        "signature": signature,
    }


class AppUpdateManifest(TypedDict):
    # meiva:note
    # Tauri's updater reads `version` and `platforms` from the manifest; `commit` records the Git SHA packaged into the release so the client release workflow knows whether `ui/app` has changed since the last published desktop build.

    version: str
    platforms: dict[str, dict[str, str]]
    commit: NotRequired[str]


# meiva:note
# Version-only commands also run with the runner's bare `python3`. Argparse fills this typed
# namespace directly, and the signing dependency is loaded only when verifying a signed archive.
class _Arguments(argparse.Namespace):
    command: str | None
    cargo_version: str
    build_number: int
    current: Path
    tag: str
    version: str | None
    commit: str | None
    artifacts: Path
    repo: str
    out: Path


def _resolve_manifest_version(tag: str, version: str | None) -> str:
    match = _TAG.fullmatch(tag)
    if match is None:
        raise ValueError(f"'{tag}' is not an app-v or client-v SemVer tag")
    tag_version = match.group("version")
    if match.group("kind") == "client":
        if version is None:
            raise ValueError("--version is required for a client-v tag")
        semver_tuple(version)
        return version
    if version is not None and version != tag_version:
        raise ValueError(f"--version '{version}' does not match tag '{tag}'")
    return tag_version


def build_manifest(
    *,
    tag: str,
    artifacts: Path,
    repo: str,
    version: str | None = None,
    commit: str | None = None,
    tauri_config: Path = DEFAULT_TAURI_CONFIG,
) -> AppUpdateManifest:
    resolved_version = _resolve_manifest_version(tag, version)
    if commit is not None and _COMMIT.fullmatch(commit) is None:
        raise ValueError(f"'{commit}' is not a full commit SHA")
    if len(repo.split("/")) != 2 or any(not part for part in repo.split("/")):
        raise ValueError(f"'{repo}' is not an owner/repository name")
    if not artifacts.is_dir():
        raise ValueError(f"artifact directory does not exist: {artifacts}")

    platforms: dict[str, dict[str, str]] = {}
    macos = _signed_archive(artifacts, "*.app.tar.gz", "macOS")
    if macos is not None:
        archive, signature = macos
        _verify_signature(archive, signature, tauri_config)
        entry = _platform_entry(repo, tag, archive, signature)
        # The universal archive contains both slices; the updater identifies
        # the running slice, so both target keys point at the same asset.
        platforms["darwin-aarch64"] = entry
        platforms["darwin-x86_64"] = entry

    manifest: AppUpdateManifest = {"version": resolved_version, "platforms": platforms}
    if commit is not None:
        manifest["commit"] = commit
    return manifest


def _add_manifest_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--tag", required=True)
    parser.add_argument("--version", default=None)
    parser.add_argument("--commit", default=None)
    parser.add_argument("--artifacts", required=True, type=Path)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--out", required=True, type=Path)


def main(argv: list[str]) -> int:
    if argv and argv[0] in {"version-name", "assert-advances", "manifest"}:
        parser = argparse.ArgumentParser(description=__doc__)
        commands = parser.add_subparsers(dest="command", required=True)

        version_parser = commands.add_parser(
            "version-name", help="print the monotonic SemVer for a build"
        )
        version_parser.add_argument("--cargo-version", required=True)
        version_parser.add_argument("--build-number", type=int, required=True)

        guard_parser = commands.add_parser(
            "assert-advances", help="fail unless the version is newer than Latest's macOS manifest"
        )
        guard_parser.add_argument("--current", type=Path, required=True)
        guard_parser.add_argument("--version", required=True)

        manifest_parser = commands.add_parser("manifest", help="write latest.json")
        _add_manifest_arguments(manifest_parser)

        args = parser.parse_args(argv, namespace=_Arguments())
        if args.command == "version-name":
            print(build_version_name(args.cargo_version, args.build_number))
            return 0
        if args.command == "assert-advances":
            if args.version is None:
                raise ValueError("--version is required")
            assert_version_advances(current=args.current, version=args.version)
            print(f"version {args.version} advances Latest")
            return 0
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        _add_manifest_arguments(parser)
        args = parser.parse_args(argv, namespace=_Arguments())

    manifest = build_manifest(
        tag=args.tag,
        artifacts=args.artifacts,
        repo=args.repo,
        version=args.version,
        commit=args.commit,
    )
    args.out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
