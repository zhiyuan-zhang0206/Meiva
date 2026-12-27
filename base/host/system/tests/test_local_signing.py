from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from base.host.system import local_signing


def test_sign_binary_arguments_for_certificate_and_adhoc(tmp_path: Path) -> None:
    binary = tmp_path / "meiva-host-root"
    app_dir = tmp_path / "helper"

    cert_argv = local_signing.sign_binary_arguments(
        binary,
        identifier="com.meiva.host-root",
        app_dir=app_dir,
    )
    assert cert_argv == [
        local_signing.CODESIGN,
        "--force",
        "--sign",
        local_signing.IDENTITY_NAME,
        "--keychain",
        str(local_signing.keychain_path(app_dir)),
        "--timestamp=none",
        "--identifier",
        "com.meiva.host-root",
        str(binary),
    ]

    adhoc_argv = local_signing.sign_binary_arguments(
        binary,
        identifier="com.meiva.host-root",
        app_dir=None,
    )
    assert adhoc_argv == [
        local_signing.CODESIGN,
        "--force",
        "--sign",
        "-",
        "--identifier",
        "com.meiva.host-root",
        str(binary),
    ]


def test_require_validates_keychain_password_and_search_list(tmp_path: Path) -> None:
    app_dir = tmp_path / "helper"
    keychain = local_signing.keychain_path(app_dir)
    password = local_signing.password_path(app_dir)
    other = tmp_path / "other.keychain-db"

    with pytest.raises(local_signing.SigningIdentityError, match="no signing identity"):
        local_signing.require(
            lambda _cmd: subprocess.CompletedProcess([], 0, b"", b""), app_dir=app_dir
        )

    app_dir.mkdir()
    _ = keychain.write_bytes(b"keychain")
    with pytest.raises(local_signing.SigningIdentityError, match="password record"):
        local_signing.require(
            lambda _cmd: subprocess.CompletedProcess([], 0, b"", b""), app_dir=app_dir
        )

    _ = password.write_text("secret-pass\n", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        if cmd[1] == "find-identity":
            out = f'  1) ABCDEF "{local_signing.IDENTITY_NAME}" (CSSMERR_TP_NOT_TRUSTED)\n'
            return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")
        if cmd[1] == "list-keychains" and "-s" not in cmd:
            out = f'    "{other}"\n'
            return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    local_signing.require(fake_run, app_dir=app_dir)
    assert calls[0] == [
        local_signing.SECURITY,
        "unlock-keychain",
        "-p",
        "secret-pass",
        str(keychain),
    ]
    assert [
        local_signing.SECURITY,
        "list-keychains",
        "-d",
        "user",
        "-s",
        str(other),
        str(keychain),
    ] in calls


def test_require_rejects_missing_identity_and_rival_keychain(tmp_path: Path) -> None:
    app_dir = tmp_path / "helper"
    app_dir.mkdir()
    keychain = local_signing.keychain_path(app_dir)
    _ = keychain.write_bytes(b"keychain")
    _ = local_signing.password_path(app_dir).write_text("secret-pass\n", encoding="utf-8")

    def no_identity(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
        if cmd[1] == "find-identity":
            return subprocess.CompletedProcess(cmd, 0, b"     0 identities found\n", b"")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    with pytest.raises(
        local_signing.SigningIdentityError, match=f"no {local_signing.IDENTITY_NAME!r}"
    ):
        local_signing.require(no_identity, app_dir=app_dir)

    rival = tmp_path / "rival.keychain-db"
    _ = rival.write_bytes(b"keychain")

    def with_rival(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
        if cmd[1] == "find-identity":
            out = f'  1) ABCDEF "{local_signing.IDENTITY_NAME}" (CSSMERR_TP_NOT_TRUSTED)\n'
            return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")
        if cmd[1] == "list-keychains" and "-s" not in cmd:
            out = f'    "{keychain}"\n    "{rival}"\n'
            return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    with pytest.raises(local_signing.SigningIdentityError, match="ambiguous"):
        local_signing.require(with_rival, app_dir=app_dir)


@pytest.mark.requires_host("darwin")
def test_adhoc_codesign_sets_fixed_identifier_on_real_mach_o(tmp_path: Path) -> None:
    binary = tmp_path / "meiva-host-root"
    _ = shutil.copyfile("/usr/bin/true", binary)
    binary.chmod(0o755)

    sign_cmd = local_signing.sign_binary_arguments(
        binary,
        identifier="com.meiva.host-root",
        app_dir=None,
    )
    signed = subprocess.run(sign_cmd, capture_output=True, text=True, check=False)  # noqa: S603
    assert signed.returncode == 0, signed.stderr

    verified = subprocess.run(  # noqa: S603
        [local_signing.CODESIGN, "--verify", "--strict", str(binary)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr

    info = subprocess.run(  # noqa: S603
        [local_signing.CODESIGN, "-dv", str(binary)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert info.returncode == 0, info.stderr
    assert "Identifier=com.meiva.host-root" in (info.stdout + info.stderr)
